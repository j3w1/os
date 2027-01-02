"""Hosted CI proofs for PoD#3 and PoD#4 of j3w1/os#494 across real OS+Pod return swaps.

Drives real `om_release_lane` + `om_pod_install` (`old -> new -> old -> new`) against an
isolated owner HOME, executing the real placed `~/.local/bin/pod` launcher and real durable
Pod logs (`~/.local/state/pod/objectives/*.jsonl`), with only `orca` and `gh` replaced by
isolated stand-ins. Never touches the real HOME, real Orca, or real GitHub.
"""

from __future__ import annotations

import contextlib
import json
import os
import pathlib
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import support  # noqa: F401
import importlib.util
import om_coordinator_launch as coord_launch
import om_pod_install
import om_release
import om_release_lane as lane
from test_pod_install import _build_verified_installed_release

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
FAKE_ORCA_SCRIPT = REPO_ROOT / 'tests/pod/tests/core/fake_orca.py'
FAKE_GH_SCRIPT = REPO_ROOT / 'tests/pod/tests/core/fake_gh.py'

SLUG = 'acme/widgets'
REPO_DIR_KEY = 'acme--widgets'
OLD_VER = '0.6.900'
NEW_VER = '0.6.901'
BASE_ROUTES = (
    'schema: pod/v2\n'
    'routes:\n'
    '  claude/opus/high: enabled\n'
    '  codex/sol/high: enabled\n'
    '  codex/sol/low: disabled\n'
    'preferred: claude/opus/high\n'
    'pinned: null\n'
    'profiles:\n'
    '  review-fast: review claude/opus/high\n'
    '  review-deep: review codex/sol/high\n'
    'default_profiles:\n'
    '  review: review-fast\n'
    'review_agents: [codex, claude]\n'
)
REQUIRED_RULES = 'schema: pod-project/v1\nreview: required\n'
ISSUE_BODY = '## Proof of Done\n- [ ] it works\n'


def _load_fake_orca_module():
    spec = importlib.util.spec_from_file_location('_pod_return_fake_orca', FAKE_ORCA_SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


FAKE_ORCA_MOD = _load_fake_orca_module()


class PodReturnContinuityTests(unittest.TestCase):
    """Real placed Pod launcher + real durable log continuity across OS+Pod return."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls._tpl_dir = pathlib.Path(tempfile.mkdtemp(prefix='om-pod-cont-tpl-'))
        cls.rel_old_tpl = _build_verified_installed_release(
            cls._tpl_dir / 'rel-old',
            version=OLD_VER,
            commit='a' * 40,
            tree='1' * 40,
            manifest_digest='2' * 64,
            pod_edits={'VERSION': f'{OLD_VER}\n'.encode('ascii')},
        )
        cls.rel_new_tpl = _build_verified_installed_release(
            cls._tpl_dir / 'rel-new',
            version=NEW_VER,
            commit='b' * 40,
            tree='3' * 40,
            manifest_digest='4' * 64,
            pod_edits={'VERSION': f'{NEW_VER}\n'.encode('ascii')},
        )

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls._tpl_dir, ignore_errors=True)
        super().tearDownClass()

    def setUp(self) -> None:
        super().setUp()
        self.root = pathlib.Path(tempfile.mkdtemp(prefix='om-pod-cont-'))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

        self.home = self.root / 'home'
        self.home.mkdir(mode=0o700)
        self.installed = self.root / 'installed'
        self.rollback = self.root / 'rollback'
        self.bindir = self.root / 'bindir'
        self.fake_bin = self.root / 'fake-bin'
        self.empty_proc = self.root / 'empty-proc'
        for folder in (self.rollback, self.bindir, self.fake_bin, self.empty_proc):
            folder.mkdir(mode=0o755)

        # Standalone fake orca & gh shims on PATH (real Pod launcher invokes these).
        py = shlex.quote(sys.executable)
        self._write_exec(self.fake_bin / 'orca', f'#!/bin/sh\nexec {py} -B {shlex.quote(str(FAKE_ORCA_SCRIPT))} "$@"\n')
        self._write_exec(self.fake_bin / 'gh', f'#!/bin/sh\nexec {py} -B {shlex.quote(str(FAKE_GH_SCRIPT))} "$@"\n')
        self.orca_file = self.root / 'orca.json'
        self.gh_file = self.root / 'gh.json'
        self.gh_file.write_text(json.dumps({'issues': {}, 'prs': {}, 'checks': []}), encoding='utf-8')
        self.orca_file.write_text(json.dumps({
            'runs': {}, 'tasks': {}, 'workers': {}, 'requests': {}, 'bound': {},
            'starts': 0, 'fail': None, 'runtime_id': 'rt-1',
        }), encoding='utf-8')

        # Wire lane globals to isolated temporary roots.
        for target, attr, val in (
            (lane, 'INSTALLED', self.installed),
            (lane, 'ROLLBACK', self.rollback),
            (lane, 'BINDIR', self.bindir),
            (lane, 'RECORD', self.root / 'release-lane.json'),
            (lane, 'ROOT_UID', os.getuid()),
            (lane, 'POD_PLACE_ENABLED', True),
            (om_release, 'transaction_lock', lambda *_a, **_kw: contextlib.nullcontext()),
        ):
            patcher = patch.object(target, attr, val)
            patcher.start()
            self.addCleanup(patcher.stop)

        # Path-only env accepted by om_pod_install (strictly keys in _PATH_ENV_KEYS).
        self.pod_path_env = {
            'XDG_DATA_HOME': str(self.home / '.local/share'),
            'XDG_CONFIG_HOME': str(self.home / '.config'),
            'XDG_STATE_HOME': str(self.home / '.local/state'),
        }

        # Seed installed OS release = rel_old and place real Pod bundle + launcher into self.home.
        shutil.copytree(self.rel_old_tpl, self.installed)
        placed = om_pod_install.place(
            self.installed,
            home=self.home,
            env=self.pod_path_env,
            proc_root=self.empty_proc,
        )
        self.assertEqual(placed['version'], OLD_VER)
        self.write_routes(BASE_ROUTES)

        # Isolated bare origin + main checkout + linked worktree `work`.
        self.bare = self.root / 'origin.git'
        self.main_repo = self.root / 'main-repo'
        self.repo = self.root / 'job'
        self._git(self.root, 'init', '-q', '--bare', '-b', 'main', str(self.bare))
        self._git(self.root, 'init', '-q', '-b', 'main', str(self.main_repo))
        url = f'https://github.com/{SLUG}.git'
        self._git(self.main_repo, 'config', f'url.{self.bare}.insteadOf', url)
        self._git(self.main_repo, 'remote', 'add', 'origin', url)
        self._commit_in(self.main_repo, {'README.md': 'start\n'}, 'init')
        self._git(self.main_repo, 'push', '-q', 'origin', 'main')
        self._git(self.main_repo, 'worktree', 'add', '-q', '-b', 'work', str(self.repo), 'main')
        self.sits_in(self.repo, 'term_one')

    @staticmethod
    def _write_exec(path: pathlib.Path, body: str) -> pathlib.Path:
        path.write_text(body, encoding='utf-8')
        path.chmod(0o755)
        return path

    def _git_env(self) -> dict[str, str]:
        return {
            'PATH': f'{self.fake_bin}:/usr/bin:/bin',
            'HOME': str(self.home),
            'GIT_CONFIG_GLOBAL': os.devnull,
            'GIT_CONFIG_SYSTEM': os.devnull,
            'GIT_CONFIG_COUNT': '2',
            'GIT_CONFIG_KEY_0': 'maintenance.auto',
            'GIT_CONFIG_VALUE_0': 'false',
            'GIT_CONFIG_KEY_1': 'gc.auto',
            'GIT_CONFIG_VALUE_1': '0',
            'GIT_AUTHOR_NAME': 't',
            'GIT_AUTHOR_EMAIL': 't@example.invalid',
            'GIT_COMMITTER_NAME': 't',
            'GIT_COMMITTER_EMAIL': 't@example.invalid',
        }

    def _git(self, cwd: pathlib.Path, *args: str) -> str:
        proc = subprocess.run(
            ['git', *args],
            cwd=cwd,
            env=self._git_env(),
            check=True,
            capture_output=True,
            text=True,
        )
        return proc.stdout.strip()

    def _commit_in(self, repo: pathlib.Path, files: dict[str, str | None], message: str = 'change') -> str:
        for name, text in files.items():
            target = repo / name
            target.parent.mkdir(parents=True, exist_ok=True)
            if text is None:
                target.unlink()
            else:
                target.write_text(text, encoding='utf-8')
        self._git(repo, 'add', '-A')
        self._git(repo, 'commit', '-q', '-m', message)
        return self._git(repo, 'rev-parse', 'HEAD')

    def commit(self, files: dict[str, str | None], message: str = 'change') -> str:
        return self._commit_in(self.repo, files, message)

    def project(self, text: str) -> None:
        self._commit_in(self.main_repo, {'.pod/config.yaml': text}, 'rules')
        self._git(self.main_repo, 'push', '-q', 'origin', 'main')
        self._git(self.repo, 'reset', '-q', '--hard', 'main')

    def write_routes(self, text: str) -> pathlib.Path:
        cfg = self.home / '.config/pod/config.yaml'
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(text, encoding='utf-8')
        return cfg

    def pod_env(self, *, handle: str = 'term_one', extra: dict[str, str] | None = None) -> dict[str, str]:
        env = {
            **self._git_env(),
            'XDG_DATA_HOME': str(self.home / '.local/share'),
            'XDG_CONFIG_HOME': str(self.home / '.config'),
            'XDG_STATE_HOME': str(self.home / '.local/state'),
            'XDG_CACHE_HOME': str(self.home / '.cache'),
            'FAKE_ORCA_STATE': str(self.orca_file),
            'FAKE_GH_STATE': str(self.gh_file),
            'ORCA_TERMINAL_HANDLE': handle,
            'PYTHONDONTWRITEBYTECODE': '1',
        }
        if extra:
            env.update(extra)
        return env

    @property
    def launcher(self) -> pathlib.Path:
        return self.home / '.local/bin/pod'

    def pod_version(self) -> str:
        proc = subprocess.run(
            [str(self.launcher), '--version'],
            cwd=self.repo,
            env=self.pod_env(),
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        return proc.stdout.strip()

    def pod(
        self,
        *argv: str,
        cwd: pathlib.Path | None = None,
        code: int = 0,
        handle: str = 'term_one',
        extra_env: dict[str, str] | None = None,
    ) -> dict:
        proc = subprocess.run(
            [str(self.launcher), *argv, '--json'],
            cwd=cwd or self.repo,
            env=self.pod_env(handle=handle, extra=extra_env),
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, code, f'pod {argv} rc={proc.returncode}\nstdout={proc.stdout}\nstderr={proc.stderr}')
        payload = json.loads(proc.stdout)
        return payload['refused'] if code == 2 else payload

    def log_path(self, objective: str) -> pathlib.Path:
        return self.home / '.local/state/pod/objectives' / REPO_DIR_KEY / f'{objective}.jsonl'

    def entries(self, objective: str) -> list[dict]:
        path = self.log_path(objective)
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]

    # --- Stand-in helpers ---

    def gh(self) -> dict:
        return json.loads(self.gh_file.read_text(encoding='utf-8'))

    def set_gh(self, **changes) -> None:
        self.gh_file.write_text(json.dumps({**self.gh(), **changes}), encoding='utf-8')

    def issue(self, number: int, title: str, body: str = ISSUE_BODY) -> None:
        state = self.gh()
        state['issues'][str(number)] = {'title': title, 'body': body}
        self.gh_file.write_text(json.dumps(state), encoding='utf-8')

    def pull_request(
        self,
        number: int = 7,
        *,
        head: str | None = None,
        state: str = 'OPEN',
        base: str = 'main',
        branch: str = 'work',
        checks: str | None = 'pass',
    ) -> str:
        head = head or self._git(self.repo, 'rev-parse', 'HEAD')
        self._git(self.repo, 'push', '-q', '-f', 'origin', f'HEAD:refs/heads/{branch}')
        cur = self.gh()
        cur['prs'][str(number)] = {
            'number': number, 'state': state, 'isDraft': False, 'headRefOid': head,
            'headRefName': branch, 'baseRefName': base, 'mergeCommit': None,
            'mergedAt': None, 'url': '', 'mergeStateStatus': 'CLEAN',
        }
        cur['checks'] = [] if checks is None else [{'name': 'linux', 'bucket': checks, 'state': checks.upper()}]
        self.gh_file.write_text(json.dumps(cur), encoding='utf-8')
        return head

    def orca(self) -> dict:
        return json.loads(self.orca_file.read_text(encoding='utf-8'))

    def set_orca(self, **changes) -> None:
        self.orca_file.write_text(json.dumps({**self.orca(), **changes}), encoding='utf-8')

    def sits_in(self, folder: pathlib.Path, handle: str = 'term_one') -> None:
        known = dict(self.orca().get('terminal_show_replies', {}))
        known[handle] = {'terminal': {'handle': handle, 'worktreePath': str(folder), 'connected': True}}
        self.set_orca(terminal_show_replies=known)

    def finish(self, task: str, result: dict | None, *, outcome: str = 'succeeded', text: str = 'Done.') -> None:
        state = self.orca()
        body = text + ('\n' + json.dumps(result) if result is not None else '')
        state['tasks'][task].update(
            status='completed' if outcome == 'succeeded' else 'failed',
            result=json.dumps({'outcome': outcome, 'subject': 'report', 'body': body}),
        )
        for worker in state['workers'].values():
            if worker['taskId'] == task:
                kept = worker.get('ownWorktree')
                worker.update(
                    workerState=outcome,
                    dispatchStatus='completed',
                    terminalState='retained' if kept else 'reclaimable',
                )
        self.orca_file.write_text(json.dumps(state), encoding='utf-8')

    # --- Real OS+Pod lane swap helpers ---

    def _base_record(self, tx_id: str) -> dict:
        return {
            'schema': 1, 'transaction_id': tx_id, 'status': 'ACCEPT', 'phase': 'ACCEPT',
            'prior': None, 'candidate': None, 'highest_attempted_version': NEW_VER,
            'interrupted': False, 'snapshot': None, 'restorable': False,
            'prior_runner_sha256': None, 'prior_recover_capable': False,
            'checks': {}, 'reason': '', 'restore': None,
        }

    def upgrade_to_new(self, tx_id: str) -> dict:
        """Run real snapshot_pod_prior + installed OS swap + place_pod (old -> new)."""
        rec = self._base_record(tx_id)
        lane.save(rec)
        lane.snapshot_pod_prior(rec, home=self.home, current_release_root=self.installed, env=self.pod_path_env)
        shutil.rmtree(self.installed)
        shutil.copytree(self.rel_new_tpl, self.installed)
        res = lane.place_pod(rec, self.installed, proc_root=self.empty_proc)
        self.assertEqual(res['pod']['state'], 'placed', res)
        self.assertEqual(om_pod_install.read_receipt(self.home / '.local/share/pod/install.json')['target']['version'], NEW_VER)
        self.assertEqual(self.pod_version(), NEW_VER)
        return rec

    def return_to_old(self, rec: dict) -> dict:
        """Run real installed OS return + restore_pod (new -> old)."""
        shutil.rmtree(self.installed)
        shutil.copytree(self.rel_old_tpl, self.installed)
        rec.update(status='RESTORE', phase='RESTORE', restore={'state': 'restored_unaccepted', 'step': 'pod_restore'})
        lane.save(rec)
        res = lane.restore_pod(rec, proc_root=self.empty_proc)
        self.assertEqual(res['pod']['state'], 'restored', res)
        self.assertEqual(om_pod_install.read_receipt(self.home / '.local/share/pod/install.json')['target']['version'], OLD_VER)
        self.assertEqual(self.pod_version(), OLD_VER)
        return res

    # --- High-level Pod CLI flows ---

    def implement_once(
        self,
        files: dict[str, str | None],
        *,
        objective: str | None = None,
        title: str = 'write',
    ) -> tuple[str, dict]:
        args = ['dispatch', '--role', 'implement', '--title', title, '--spec', 'Do it.']
        if objective:
            args += ['-o', objective]
        started = self.pod(*args)
        commit = self.commit(files)
        self.finish(started['task'], {'outcome': 'succeeded', 'commit': commit, 'summary': 'done'})
        acc_args = ['accept', started['assignment'], '--integrated', commit]
        if objective:
            acc_args += ['-o', objective]
        return commit, self.pod(*acc_args)

    def review_once(
        self,
        verdict: str = 'pass',
        findings: list | None = None,
        *,
        objective: str | None = None,
        profile: str = 'review-deep',
        title: str = 'review',
    ) -> dict:
        args = ['dispatch', '--profile', profile, '--title', title, '--spec', 'Review it.']
        if objective:
            args += ['-o', objective]
        started = self.pod(*args)
        self.finish(started['task'], {
            'outcome': 'succeeded', 'verdict': verdict, 'findings': findings or [], 'summary': 'read',
        })
        acc_args = ['accept', started['assignment']]
        if objective:
            acc_args += ['-o', objective]
        return self.pod(*acc_args)

    # =========================================================================
    # 1. Isolation proof (OS lead point #1)
    # =========================================================================

    def test_isolation_proves_real_placed_launcher_log_and_no_host_reach(self):
        env = self.pod_env()
        self.assertEqual(shutil.which('orca', path=env['PATH']), str(self.fake_bin / 'orca'))
        self.assertEqual(shutil.which('gh', path=env['PATH']), str(self.fake_bin / 'gh'))
        for forbidden in ('POD_STATE_HOME', 'POD_CONFIG_HOME', 'POD_CACHE_HOME', 'GH_TOKEN', 'GITHUB_TOKEN', 'ORCA_CLI_COMMAND'):
            self.assertNotIn(forbidden, env)
        self.assertEqual(env['HOME'], str(self.home))
        self.assertTrue(self.launcher.is_file())
        self.assertIn(str(self.home / '.agents/skills/pod/scripts/pod.py'), self.launcher.read_text(encoding='utf-8'))

        # Verify real HOME's ~/.local/state/pod is completely untouched before and after Pod activity.
        real_home_obj = pathlib.Path.home() / '.local/state/pod/objectives' / REPO_DIR_KEY / 'iso-sentinel.jsonl'
        self.assertFalse(real_home_obj.exists())

        self.assertEqual(self.pod_version(), OLD_VER)
        self.pod('open', '--objective', 'iso-sentinel', '--text', 'Check isolation', '--criterion', 'isolated')
        self.assertTrue(self.log_path('iso-sentinel').is_file())
        self.assertTrue(str(self.log_path('iso-sentinel')).startswith(str(self.home)))
        self.assertFalse(real_home_obj.exists())

        rec = self.upgrade_to_new('a' * 32)
        self.assertEqual(self.pod('status', '--local', '-o', 'iso-sentinel')['objective'], 'iso-sentinel')
        self.return_to_old(rec)
        self.assertEqual(self.pod('status', '--local', '-o', 'iso-sentinel')['objective'], 'iso-sentinel')
        self.upgrade_to_new('b' * 32)
        self.assertEqual(self.pod('status', '--local', '-o', 'iso-sentinel')['objective'], 'iso-sentinel')
        self.assertFalse(real_home_obj.exists())

    # =========================================================================
    # 2. PoD#3: two pending actions, sibling on new version, 3 interruption pts
    # =========================================================================

    def test_pod3_two_pending_actions_sibling_and_three_interruption_points(self):
        self.project(REQUIRED_RULES)
        self.issue(5, 'Pre-switch job', ISSUE_BODY)
        self.pod('open', '--issue', '5')

        # Action 1: interrupt AFTER remote success (lost reply from Orca worker-start).
        self.set_orca(lose_reply=True)
        err1 = self.pod('dispatch', '-o', 'issue-5', '--role', 'investigate', '--title', 'act-1', '--spec', 'First.', code=2)
        self.assertEqual(err1['code'], 'orca_unknown')
        self.assertEqual(self.orca()['starts'], 1)
        orig_req_keys = list(self.orca()['requests'].keys())
        self.assertEqual(len(orig_req_keys), 1)

        # Action 2: interrupt BEFORE send (worker-start failed before creating a worker) + recorded wait.
        self.set_orca(fail='worker-start')
        err2 = self.pod('dispatch', '-o', 'issue-5', '--role', 'implement', '--title', 'act-2', '--spec', 'Second.', code=2)
        self.assertEqual(err2['code'], 'orca_unknown')
        self.assertEqual(self.orca()['starts'], 1)  # nothing created remotely for a2
        self.pod('record', '-o', 'issue-5', '--wait', 'parked:pending-check', '--note', 'two actions pending')

        # Upgrade old -> new.
        rec = self.upgrade_to_new('c' * 32)

        # Advance a sibling objective on the new version (0.6.901).
        self.pod('open', '--objective', 'sibling', '--text', 'Sibling on new', '--criterion', 'sibling kept', '--no-delivery')
        self.pod('record', '-o', 'sibling', '--decision', 'Sibling decided on 0.6.901', '--met', 'c1', '--why', 'verified on new')
        sib_new = self.pod('status', '--local', '-o', 'sibling')
        self.assertEqual(sib_new['state'], 'closed')
        self.assertEqual([e['text'] for e in self.entries('sibling') if e.get('fact') == 'decision'],
                         ['Sibling decided on 0.6.901'])

        # Interruption AFTER durable append before reply: record a durable decision on issue-5,
        # simulating the caller crashing after the JSONL write before reading stdout.
        self.pod('record', '-o', 'issue-5', '--decision', 'Use single durable decision')
        dec_entries = [e for e in self.entries('issue-5') if e.get('fact') == 'decision']
        self.assertEqual(len(dec_entries), 1)

        # Return new -> old.
        self.return_to_old(rec)

        # Sibling's latest state written on new version is preserved intact after return.
        sib_after = self.pod('status', '--local', '-o', 'sibling')
        self.assertEqual(sib_after['state'], 'closed')
        self.assertEqual([e['text'] for e in self.entries('sibling') if e.get('fact') == 'decision'],
                         ['Sibling decided on 0.6.901'])
        self.assertTrue(any('c1 met' in c for c in sib_after['criteria']))

        # Durable decision on issue-5 is preserved cleanly (exactly 1 durable decision).
        st_ret = self.pod('status', '--local', '-o', 'issue-5')
        self.assertEqual([e['text'] for e in self.entries('issue-5') if e.get('fact') == 'decision'],
                         ['Use single durable decision'])
        self.assertEqual([w['value'] for w in st_ret['waits']], ['pending-check'])

        # Retry Action 1 (after remote success): reuses original request ID, never mints a 2nd worker.
        ret1 = self.pod('dispatch', '-o', 'issue-5', '--retry', 'a1')
        self.assertEqual(ret1['dispatch'], 'ctx_1')
        self.assertEqual(self.orca()['starts'], 1)
        self.assertEqual(list(self.orca()['requests'].keys()), orig_req_keys)

        # Retry Action 2 (interrupted before worker-start): --retry reads absence, marks unused task_2 failed,
        # and voids a2 (starts stays 1); a clean dispatch then creates task_3 / ctx_3 as the 2nd worker (starts=2, workers=2).
        ret2 = self.pod('dispatch', '-o', 'issue-5', '--retry', 'a2')
        self.assertTrue(ret2['void'])
        self.assertEqual(self.orca()['starts'], 1)
        self.assertEqual(len(self.orca()['workers']), 1)
        act3 = self.pod('dispatch', '-o', 'issue-5', '--role', 'implement', '--title', 'act-3', '--spec', 'Second clean.')
        self.assertEqual(act3['dispatch'], 'ctx_3')
        self.assertEqual(self.orca()['starts'], 2)
        self.assertEqual(len(self.orca()['workers']), 2)

        # Interruption AFTER durable append before reply: finish a1 and run `pod accept` discarding its reply
        # (simulating caller killed after durable append to issue-5.jsonl before reading stdout), then swap old -> new
        # and repeat both `pod accept a1` and `pod dispatch --retry a1` — proving `already: True` and ZERO duplicate entries!
        self.finish(ret1['task'], {'outcome': 'succeeded', 'summary': 'investigated'})
        subprocess.run(
            [str(self.launcher), 'accept', '-o', 'issue-5', 'a1', '--json'],
            cwd=self.repo, env=self.pod_env(), check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=60,
        )
        entries_after_append = len(self.entries('issue-5'))

        # Re-upgrade old -> new: sibling + issue-5 durable state stay consistent; repeating accept/retry appends 0 entries.
        self.upgrade_to_new('d' * 32)
        self.assertEqual([e['text'] for e in self.entries('sibling') if e.get('fact') == 'decision'],
                         ['Sibling decided on 0.6.901'])
        self.assertEqual([e['text'] for e in self.entries('issue-5') if e.get('fact') == 'decision'],
                         ['Use single durable decision'])
        rep_accept = self.pod('accept', '-o', 'issue-5', 'a1')
        self.assertEqual((rep_accept['already'], rep_accept['decision']), (True, 'read'))
        self.assertEqual(len(self.entries('issue-5')), entries_after_append)
        rep_retry = self.pod('dispatch', '-o', 'issue-5', '--retry', 'a1')
        self.assertTrue(rep_retry['already'])
        self.assertEqual(len(self.entries('issue-5')), entries_after_append)
        self.assertEqual(self.orca()['starts'], 2)

    # =========================================================================
    # 3. PoD#4 request ID + double-dispatch counter-test (OS lead point #2)
    # =========================================================================

    def test_pod4_original_request_id_and_double_dispatch_countertest(self):
        self.pod('open', '--objective', 'reqid', '--text', 'Dispatch once', '--criterion', 'one worker')
        self.set_orca(lose_reply=True)
        err = self.pod('dispatch', '-o', 'reqid', '--role', 'investigate', '--title', 'w1', '--spec', 'Build.', code=2)
        self.assertEqual(err['code'], 'orca_unknown')
        self.assertEqual(self.orca()['starts'], 1)
        orig_req = next(iter(self.orca()['requests']))

        rec = self.upgrade_to_new('e' * 32)
        self.return_to_old(rec)

        # Protected retry reuses original request ID -> exactly 1 worker.
        recovered = self.pod('dispatch', '-o', 'reqid', '--retry', 'a1')
        self.assertEqual(recovered['dispatch'], 'ctx_1')
        self.assertEqual(self.orca()['starts'], 1)
        self.assertEqual(list(self.orca()['requests']), [orig_req])
        self.assertTrue(self.pod('dispatch', '-o', 'reqid', '--retry', 'a1')['already'])
        self.assertEqual(self.orca()['starts'], 1)

        # Counter-test: take away both durable dispatch-intent readback and Orca request-ID deduplication
        # after a lost reply -> re-dispatching immediately spawns a DUPLICATE worker (starts 2 -> 3)!
        self.set_orca(lose_reply=True)
        err2 = self.pod('dispatch', '-o', 'reqid', '--role', 'investigate', '--title', 'w2', '--spec', 'Build 2.', code=2)
        self.assertEqual(err2['code'], 'orca_unknown')
        self.assertEqual(self.orca()['starts'], 2)
        lp = self.log_path('reqid')
        rows_without_a2 = [row for row in self.entries('reqid') if row.get('id') != 'a2']
        self.assertLess(len(rows_without_a2), len(self.entries('reqid')))
        lp.write_text(''.join(json.dumps(r) + '\n' for r in rows_without_a2), encoding='utf-8')
        o_state = self.orca()
        o_state['requests'] = {k: v for k, v in o_state['requests'].items() if k == orig_req}
        o_state['task_requests'] = {}
        self.orca_file.write_text(json.dumps(o_state), encoding='utf-8')
        dup = self.pod('dispatch', '-o', 'reqid', '--role', 'investigate', '--title', 'w2', '--spec', 'Build 2.')
        self.assertNotEqual(dup['dispatch'], 'ctx_2')
        self.assertEqual(self.orca()['starts'], 3)  # proves removing request-ID protection causes double dispatch

    # =========================================================================
    # 4. PoD#4 readback (accept, gate withdrawal, merge, comment, close)
    #    + double-merge & double-comment counter-tests (OS lead point #2)
    # =========================================================================

    def test_pod4_readback_accept_gate_withdrawal_merge_comment_close_and_countertests(self):
        self.project(REQUIRED_RULES + 'review_risk: echo review-deep\ngate_status: main\n')
        self.write_routes(BASE_ROUTES + 'merge_authorization: coordinator\nclose_out: true\n')
        self.issue(5, 'Deliver cleanly', ISSUE_BODY)
        self.pod('open', '--issue', '5')

        # 4a. Read-back acceptance across upgrade + return (idempotent, no duplicate accept entry).
        commit1, acc1 = self.implement_once({'src/a.py': 'v1\n'}, objective='issue-5')
        self.assertEqual(acc1['decision'], 'integrated')
        self.review_once('pass', objective='issue-5', profile='review-deep')
        self.pod('record', '-o', 'issue-5', '--met', 'c1', '--why', 'reviewed')
        self.pull_request(7, head=commit1)
        self.set_gh(require_gate_status='main', land=str(self.repo))

        rec = self.upgrade_to_new('f' * 32)
        self.return_to_old(rec)
        entries_before = len(self.entries('issue-5'))
        repeat_acc = self.pod('accept', '-o', 'issue-5', 'a1', '--integrated', commit1)
        self.assertEqual(repeat_acc['decision'], 'integrated')
        self.assertEqual(len(self.entries('issue-5')), entries_before)

        # 4b. Read-back gate withdrawal across upgrade + return.
        rec1 = self.upgrade_to_new('1' * 32)
        self.set_gh(lose_status_reply=True)
        gerr = self.pod('deliver', '-o', 'issue-5', code=2)
        self.assertEqual(gerr['code'], 'gate_status_failed')
        self.assertEqual(self.gh()['statuses'][commit1]['Pod gate']['state'], 'success')
        self.assertEqual(self.gh().get('merges', 0), 0)

        # Return to old, move head -> deliver withdraws Pod gate on old head before judging new head.
        self.return_to_old(rec1)
        self.set_gh(lose_status_reply=False)
        commit2 = self.commit({'src/a.py': 'v2\n'}, 'second commit')
        self.pull_request(7, head=commit2)
        self.set_gh(require_gate_status='main', land=str(self.repo))
        gclosed = self.pod('deliver', '-o', 'issue-5', code=2)
        self.assertEqual(gclosed['code'], 'gate_closed')
        self.assertEqual(self.gh()['statuses'][commit1]['Pod gate']['state'], 'failure')

        # 4c. Read-back merge_unknown + comment + already-closed issue across OS+Pod swaps:
        # Step 1: On NEW_VER, `gh pr merge` merges PR #7 remotely then loses reply AND immediate `pr view` fails -> merge_unknown.
        self.review_once('pass', objective='issue-5', profile='review-deep')
        rec3 = self.upgrade_to_new('3' * 32)
        gh_real = self.fake_bin / 'gh.real'
        shutil.copy2(self.fake_bin / 'gh', gh_real)
        marker5 = self.root / 'merged-5'
        self._write_exec(
            self.fake_bin / 'gh',
            f'#!/bin/sh\n'
            f'if [ -e {shlex.quote(str(marker5))} ]; then exit 1; fi\n'
            f'if [ "$1 $2" = "pr merge" ]; then {shlex.quote(str(gh_real))} "$@"; touch {shlex.quote(str(marker5))}; exit 1; fi\n'
            f'exec {shlex.quote(str(gh_real))} "$@"\n',
        )
        try:
            m5_err = self.pod('deliver', '-o', 'issue-5', code=2)
        finally:
            shutil.copy2(gh_real, self.fake_bin / 'gh')
            marker5.unlink(missing_ok=True)
        self.assertEqual(m5_err['code'], 'merge_unknown')
        self.assertEqual((self.gh()['merges'], self.gh()['merge_attempts']), (1, 1))
        self.assertEqual(self.gh()['prs']['7']['state'], 'MERGED')

        # Step 2: Return new -> old with unsettled merge_unknown intent.
        # Wrap `gh issue close` so close succeeds remotely (state=CLOSED, closes=1) then exits 1 (lost close reply),
        # and also lose the `issue comment` reply. Retrying `pod deliver` on OLD_VER must settle merge via read-back
        # without a 2nd merge, settle comment via read-back without a 2nd comment, and report unfinished close.
        self.return_to_old(rec3)
        self.set_gh(lost=['issue comment'], fail=[])
        self._write_exec(
            self.fake_bin / 'gh',
            f'#!/bin/sh\n'
            f'if [ "$1 $2" = "issue close" ]; then {shlex.quote(str(gh_real))} "$@"; exit 1; fi\n'
            f'exec {shlex.quote(str(gh_real))} "$@"\n',
        )
        try:
            delivered = self.pod('deliver', '-o', 'issue-5')
        finally:
            shutil.copy2(gh_real, self.fake_bin / 'gh')
        self.assertEqual((delivered['merged'], delivered['state']), (commit2, 'closed'))
        self.assertIn('did not close', delivered['ended']['unfinished'])
        self.assertEqual((self.gh()['merges'], self.gh()['merge_attempts']), (1, 1))
        self.assertEqual((len(self.gh()['comments']), self.gh()['closes']), (1, 1))
        self.assertEqual(self.gh()['issues']['5']['state'], 'CLOSED')

        # Step 3: Swap old -> new and finish via `pod record --note` -> reads back CLOSED issue ('already closed')
        # without calling `gh issue close` a 2nd time!
        self.set_gh(lost=[], fail=[])
        self.upgrade_to_new('a' * 32)
        fin = self.pod('record', '-o', 'issue-5', '--note', 'finish after lost close')
        self.assertEqual(fin['ended']['issue'], 'already closed')
        gh_final = self.gh()
        self.assertEqual((gh_final['merges'], gh_final['merge_attempts'], gh_final['edits'],
                          len(gh_final['comments']), gh_final['closes']), (1, 1, 1, 1, 1))

        # 4d. Double-merge counter-test (non-mutating):
        # Keep PR #8 MERGED as untouched remote ground truth in gh.json, and wrap ONLY `gh pr view`
        # to hide MERGED -> prove removing read-back triggers a 2nd `gh pr merge` attempt against the MERGED PR!
        self._git(self.repo, 'fetch', '-q', 'origin', 'main')
        self._git(self.repo, 'checkout', '-q', '-b', 'work-m', 'origin/main')
        self.issue(6, 'Double merge counter-test', ISSUE_BODY)
        self.pod('open', '--issue', '6', '--branch', 'work-m')
        cm = self.commit({'src/m.py': 'm\n'}, 'm')
        self.review_once('pass', objective='issue-6', profile='review-deep')
        self.pod('record', '-o', 'issue-6', '--met', 'c1', '--why', 'ok')
        self.pull_request(8, head=cm, branch='work-m')
        self.pod('record', '-o', 'issue-6', '--pr', '8')
        self.set_gh(land=None)
        marker = self.root / 'merged-once'
        self._write_exec(
            self.fake_bin / 'gh',
            f'#!/bin/sh\n'
            f'if [ -e {shlex.quote(str(marker))} ]; then exit 1; fi\n'
            f'if [ "$1 $2" = "pr merge" ]; then {shlex.quote(str(gh_real))} "$@"; touch {shlex.quote(str(marker))}; exit 1; fi\n'
            f'exec {shlex.quote(str(gh_real))} "$@"\n',
        )
        try:
            merr = self.pod('deliver', '-o', 'issue-6', code=2)
        finally:
            shutil.copy2(gh_real, self.fake_bin / 'gh')
            marker.unlink(missing_ok=True)
        self.assertEqual(merr['code'], 'merge_unknown')
        self.assertEqual((self.gh()['merges'], self.gh()['merge_attempts']), (2, 2))
        self.assertEqual(self.gh()['prs']['8']['state'], 'MERGED')

        # Wrap ONLY `gh pr view` to lie that PR #8 is still OPEN while gh.json stays MERGED:
        self._write_exec(
            self.fake_bin / 'gh',
            f'#!{sys.executable}\n'
            f'import json, subprocess, sys\n'
            f'proc = subprocess.run([{str(gh_real)!r}, *sys.argv[1:]], stdin=sys.stdin, capture_output=True, text=True)\n'
            f'out = proc.stdout\n'
            f'if sys.argv[1:3] == ["pr", "view"] and proc.returncode == 0 and out.strip():\n'
            f'    doc = json.loads(out); doc.update(state="OPEN", mergedAt=None, mergeCommit=None); out = json.dumps(doc) + "\\n"\n'
            f'if out: sys.stdout.write(out)\n'
            f'if proc.stderr: sys.stderr.write(proc.stderr)\n'
            f'raise SystemExit(proc.returncode)\n',
        )
        try:
            dup_m = self.pod('deliver', '-o', 'issue-6', code=2)
        finally:
            shutil.copy2(gh_real, self.fake_bin / 'gh')
        self.assertEqual(dup_m['code'], 'merge_refused')
        self.assertEqual(self.gh()['prs']['8']['state'], 'MERGED')  # remote ground truth never rewritten
        self.assertEqual(self.gh()['merge_attempts'], 3)  # proves removing pr-view read-back attempts a 2nd merge on MERGED PR
        self.assertEqual(self.gh()['merges'], 2)

        # 4e. Double-comment counter-test:
        # Prove that Pod's issue-comment read-back (gate._update_issue reading `gh issue view` comments)
        # is what prevents posting a 2nd comment after a lost `issue comment` reply.
        self._git(self.repo, 'fetch', '-q', 'origin', 'main')
        self._git(self.repo, 'checkout', '-q', '-b', 'work-c', 'origin/main')
        self.issue(9, 'Double comment counter-test', ISSUE_BODY)
        self.pod('open', '--issue', '9', '--branch', 'work-c')
        cc = self.commit({'src/c.py': 'c\n'}, 'c')
        self.review_once('pass', objective='issue-9', profile='review-deep')
        self.pod('record', '-o', 'issue-9', '--met', 'c1', '--why', 'ok')
        self.pull_request(10, head=cc, branch='work-c')
        self.set_gh(land=str(self.repo), comments=[], lost=['issue comment'], fail=[])
        # Wrap `gh` to hide posted comments from `gh issue view` (removing comment read-back protection)
        # during `deliver`'s own retry after the lost `issue comment` reply -> Pod posts a 2nd duplicate comment!
        self._write_exec(
            self.fake_bin / 'gh',
            f'#!{sys.executable}\n'
            f'import json, subprocess, sys\n'
            f'proc = subprocess.run([{str(gh_real)!r}, *sys.argv[1:]], stdin=sys.stdin, capture_output=True, text=True)\n'
            f'out = proc.stdout\n'
            f'if sys.argv[1:3] == ["issue", "view"] and proc.returncode == 0 and out.strip():\n'
            f'    doc = json.loads(out); doc["comments"] = []; out = json.dumps(doc) + "\\n"\n'
            f'if out: sys.stdout.write(out)\n'
            f'if proc.stderr: sys.stderr.write(proc.stderr)\n'
            f'raise SystemExit(proc.returncode)\n',
        )
        try:
            self.pod('deliver', '-o', 'issue-9')
        finally:
            shutil.copy2(gh_real, self.fake_bin / 'gh')
        self.assertEqual(len(self.gh()['comments']), 2)  # proves removing comment read-back causes duplicate comment

    # =========================================================================
    # 5. PoD#4: pending review, unused answer, hold, delivery/consumption/authority
    # =========================================================================

    def test_pod4_pending_review_unused_answer_hold_and_delivery_consumption_authority(self):
        self.project(REQUIRED_RULES)
        answer_file = self.root / 'verifier-answer.json'
        verifier = self._write_exec(
            self.fake_bin / 'verifier',
            f'#!{sys.executable}\n'
            f'import json, pathlib, sys\n'
            f'req = json.load(sys.stdin)\n'
            f'ans = json.loads(pathlib.Path({str(answer_file)!r}).read_text())\n'
            f'print(json.dumps({{**req, **ans}}))\n',
        )
        self.write_routes(BASE_ROUTES + f'review_cap: 1\nauthorization_verifier:\n- {verifier}\n')
        self.issue(5, 'Pending review and authority', ISSUE_BODY)
        self.pod('open', '--issue', '5')
        self.commit({'src/a.py': 'v1\n'}, 'v1')

        # Pending review + hold survive upgrade and return.
        started = self.pod('dispatch', '-o', 'issue-5', '--profile', 'review-deep', '--title', 'rev1', '--spec', 'Check.')
        self.pod('record', '-o', 'issue-5', '--wait', 'parked:owner-hold', '--note', 'holding')
        rec = self.upgrade_to_new('4' * 32)
        self.return_to_old(rec)
        st = self.pod('status', '--local', '-o', 'issue-5')
        self.assertTrue(any('a1 review not read' in a for a in st['assignments']))
        self.assertEqual([w['value'] for w in st['waits']], ['owner-hold'])

        # Distinguish DELIVERY (Pod queries Orca and sees a1 finished, not accepted) from CONSUMPTION
        # (review_rounds.failed remains 0 until `pod accept` consumes the report into the durable log).
        self.finish(started['task'], {
            'outcome': 'succeeded', 'verdict': 'fail',
            'findings': [{'path': 'src/a.py', 'required': True, 'text': 'Fix a.'}],
            'summary': 'fail 1',
        })
        st_delivered = self.pod('status', '-o', 'issue-5')
        self.assertTrue(any('a1 review finished, not accepted' in a for a in st_delivered['assignments']), st_delivered['assignments'])
        self.assertEqual(st_delivered['review_rounds']['failed'], 0)  # delivered != consumed
        self.pod('accept', '-o', 'issue-5', 'a1')
        self.assertEqual(self.pod('status', '--local', '-o', 'issue-5')['review_rounds']['failed'], 1)

        # Hit review_cap (re-scope + 2nd fail) -> record unused recommendation -> survives upgrade + return.
        self.pod('record', '-o', 'issue-5', '--scope', 'Cut optional part.')
        self.commit({'src/a.py': 'v2\n'}, 'v2')
        self.review_once('fail', [{'path': 'src/a.py', 'required': True, 'text': 'Still wrong.'}], objective='issue-5')
        self.pod('record', '-o', 'issue-5', '--recommend', 'One more round.')
        rec2 = self.upgrade_to_new('5' * 32)
        self.return_to_old(rec2)
        pending = self.pod('status', '--local', '-o', 'issue-5')['pending_decisions']
        self.assertEqual(len(pending), 1)
        self.assertEqual((pending[0]['kind'], pending[0]['recommendation']), ('review_cap', 'One more round.'))

        # Consume with delegated card -> prove AUTHORITY boundary:
        # delegated card clears review_cap, but NEVER authorizes merge or waives findings.
        answer_file.write_text(json.dumps({
            'schema': 'pod-authorization/v1', 'action': 'delegated', 'repository': SLUG,
            'objective': 'issue-5', 'kind': 'one-more-round', 'verified': True,
            'window': {'id': 'w1', 'started_at': '2026-12-14T20:00:00+08:00', 'start_words': 'Away.'},
        }), encoding='utf-8')
        self.pod('record', '-o', 'issue-5', '--delegated', 'one-more-round', '--card', 'card-1')
        self.assertEqual(self.pod('status', '--local', '-o', 'issue-5')['pending_decisions'], [])
        self.assertEqual(self.pod('record', '-o', 'issue-5', '--authorize', code=2)['code'], 'person_decides')
        self.assertEqual(self.pod('record', '-o', 'issue-5', '--waive', 'a2.1', '--why', 'delegated', code=2)['code'], 'person_decides')

    # =========================================================================
    # 6. PoD#4: both authorization modes + reject stale/withdrawn/wrong-job/target/head
    # =========================================================================

    def test_pod4_both_auth_modes_and_reject_stale_withdrawn_wrong_job_target_head(self):
        self.project(REQUIRED_RULES)
        self.issue(5, 'Consent and PR checks', ISSUE_BODY)
        self.pod('open', '--issue', '5')
        c1, _ = self.implement_once({'src/a.py': 'v1\n'}, objective='issue-5')
        self.review_once('pass', objective='issue-5', profile='review-deep')
        self.pod('record', '-o', 'issue-5', '--met', 'c1', '--why', 'ok')
        self.pull_request(7, head=c1)

        # Mode 1: person authorization preserved across upgrade + return.
        self.assertEqual(self.pod('record', '-o', 'issue-5', '--authorize', code=2)['code'], 'person_decides')
        self.pod('record', '-o', 'issue-5', '--authorize', '--words', 'merge c1')
        rec = self.upgrade_to_new('6' * 32)
        self.return_to_old(rec)
        chk_c1 = self.pod('deliver', '--check', '-o', 'issue-5')
        self.assertTrue((chk_c1['pass'], chk_c1['authorized']) == (True, True), chk_c1)
        self.assertEqual(self.pod('record', '-o', 'issue-5', '--authorize', code=2)['code'], 'person_decides')

        # Reject STALE consent after head moves.
        c2 = self.commit({'src/a.py': 'v2\n'}, 'v2')
        self.review_once('pass', objective='issue-5', profile='review-deep')
        self.pull_request(7, head=c2)
        self.assertEqual(self.pod('deliver', '-o', 'issue-5', code=2)['code'], 'authorization_required')
        self.assertEqual(self.gh().get('merges', 0), 0)

        # Reject WITHDRAWN consent across return.
        self.pod('record', '-o', 'issue-5', '--authorize', '--words', 'merge c2')
        self.pod('record', '-o', 'issue-5', '--withdraw')
        rec2 = self.upgrade_to_new('7' * 32)
        self.return_to_old(rec2)
        self.assertEqual(self.pod('deliver', '-o', 'issue-5', code=2)['code'], 'authorization_required')

        # Reject WRONG-JOB consent: standing authorization on issue-5 never authorizes job-b.
        self.pod('record', '-o', 'issue-5', '--authorize', '--standing', '--words', 'merge issue-5')
        self.sits_in(self.repo, 'term_job_b')
        self.pod('open', '--objective', 'job-b', '--text', 'Other job', '--criterion', 'done', '--branch', 'work', handle='term_job_b')
        started_b = self.pod('dispatch', '-o', 'job-b', '--profile', 'review-deep', '--title', 'rev-b', '--spec', 'Review.', handle='term_job_b')
        self.finish(started_b['task'], {'outcome': 'succeeded', 'verdict': 'pass', 'findings': [], 'summary': 'read'})
        self.pod('accept', '-o', 'job-b', started_b['assignment'], handle='term_job_b')
        self.pod('record', '-o', 'job-b', '--met', 'c1', '--why', 'ok', handle='term_job_b')
        self.assertEqual(self.pod('deliver', '-o', 'job-b', handle='term_job_b', code=2)['code'], 'authorization_required')

        # Reject UNAUTHORIZED TARGET change (PR base != objective target).
        self.pull_request(7, head=c2, base='release')
        t_err = self.pod('deliver', '-o', 'issue-5', code=2)
        self.assertEqual(t_err['code'], 'gate_closed')
        self.assertTrue(any('targets release' in n for n in t_err['detail']['needs']))

        # Reject UNAUTHORIZED HEAD change (PR head != local reviewed candidate).
        self.pull_request(7, head='9' * 40, base='main')
        h_err = self.pod('deliver', '-o', 'issue-5', code=2)
        self.assertEqual(h_err['code'], 'gate_closed')
        self.assertTrue(any('999999999999' in n for n in h_err['detail']['needs']))
        self.assertEqual(self.gh().get('merges', 0), 0)

        # Mode 2: coordinator authorization preserved across upgrade + return and self-merges once.
        self.pull_request(7, head=c2, base='main')
        self.write_routes(BASE_ROUTES + 'merge_authorization: coordinator\n')
        rec3 = self.upgrade_to_new('8' * 32)
        self.return_to_old(rec3)
        merged = self.pod('deliver', '-o', 'job-b', handle='term_job_b')
        self.assertEqual((merged['merged'], merged['state']), (c2, 'closed'))
        auth_facts = [e for e in self.entries('job-b') if e.get('fact') == 'authorization']
        self.assertEqual(auth_facts[0]['by'], 'coordinator')
        self.assertEqual(self.gh()['merges'], 1)

    # =========================================================================
    # 7. PoD#4: confirmed holder exit required for takeover
    # =========================================================================

    def test_pod4_confirmed_holder_exit_required_for_takeover(self):
        self.issue(5, 'Takeover guard', ISSUE_BODY)
        # Create an Orca Run held by term_one, then bind issue-5 to that Run.
        rc, out, err = FAKE_ORCA_MOD.dispatch(
            ['orchestration', 'run-create', '--objective', 'Takeover guard', '--json'],
            self.pod_env(handle='term_one'),
            lambda: '',
        )
        self.assertEqual(rc, 0, err)
        run_id = json.loads(out)['result']['run']['id']
        self.pod('open', '--issue', '5', '--run', run_id)

        # Route om_coordinator_launch's Orca calls exclusively to our isolated fake_orca.json.
        fake_env = self.pod_env(handle='term_two')

        def _fake_orca_call(*words, **_kw):
            rc, out, err = FAKE_ORCA_MOD.dispatch([str(w) for w in words], fake_env, lambda: '')
            data = json.loads(out) if out.strip() else {'ok': False, 'error': {'code': 'empty', 'message': err}}
            if data.get('ok'):
                return data
            eobj = data.get('error') or {}
            return {'ok': False, 'code': eobj.get('code', 'error'), 'message': eobj.get('message', ''), 'outage': eobj.get('code') == 'runtime_unavailable'}

        def _fake_local_call(_native, *argv, **_kw):
            reply = _fake_orca_call(*argv)
            if not reply.get('ok'):
                raise coord_launch.Refused(reply.get('code', 'error'), detail=reply.get('message', ''))
            return reply['result']

        rec = self.upgrade_to_new('9' * 32)
        self.return_to_old(rec)

        with (patch.object(coord_launch, '_local_call', side_effect=_fake_local_call),
              patch.object(coord_launch._LocalOrcaAdapter, 'orca', side_effect=_fake_orca_call)):
            # 1. Live holder -> takeover REFUSED.
            self.set_orca(live_terminals=['term_one'])
            with self.assertRaises(coord_launch.Refused) as ctx1:
                coord_launch.refuse_held_run(run_id, 'term_two')
            self.assertEqual(ctx1.exception.code, 'coordinator_active')

            # 2. Unconfirmed / unavailable terminal lookup -> takeover REFUSED.
            self.set_orca(live_terminals=[], terminal_show_unavailable=True)
            with self.assertRaises(coord_launch.Refused) as ctx2:
                coord_launch.refuse_held_run(run_id, 'term_two')
            self.assertEqual(ctx2.exception.code, 'coordinator_active')

            # 3. Fenced twin cannot mutate objective while term_one still holds run_id.
            self.set_orca(terminal_show_unavailable=False, live_terminals=['term_one'])
            fenced = self.pod('record', '-o', 'issue-5', '--note', 'hijack', handle='term_two', code=2)
            self.assertEqual(fenced['code'], 'not_current_owner')
            self.assertFalse(any(e.get('note') == 'hijack' for e in self.entries('issue-5')))

            # 4. Confirmed holder exit (connected=False) -> takeover ALLOWED; resume binds term_two and fences term_one.
            self.set_orca(
                live_terminals=[],
                terminal_show_replies={
                    'term_one': {'terminal': {'handle': 'term_one', 'connected': False}},
                    'term_two': {'terminal': {'handle': 'term_two', 'worktreePath': str(self.repo), 'connected': True}},
                },
            )
            coord_launch.refuse_held_run(run_id, 'term_two')  # does not raise
            resumed = self.pod('resume', '-o', 'issue-5', handle='term_two')
            self.assertEqual(resumed['run'], run_id)
            self.assertEqual(self.orca()['runs'][run_id]['coordinator_handle'], 'term_two')
            # Former holder term_one is now fenced from mutating the objective.
            old_fenced = self.pod('record', '-o', 'issue-5', '--note', 'stale holder', handle='term_one', code=2)
            self.assertEqual(old_fenced['code'], 'not_current_owner')


if __name__ == '__main__':
    unittest.main()
