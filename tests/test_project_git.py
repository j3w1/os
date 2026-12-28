"""Real Git in temporary folders; GitHub and root registration stay mocked."""
from http import server as http_server
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import support
import om_core as c
import om_project_create as create


class ProjectGitTests(unittest.TestCase):
    def test_readme_and_empty_checkout_against_a_local_remote(self):
        for initialize in ('readme', 'empty'):
            with self.subTest(initialize=initialize), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp); home = base / 'home'; home.mkdir()
                (home / 'dev').mkdir(); (home / 'worktrees').mkdir()
                remote = base / 'remote'; remote.mkdir()
                cfg = {'repos': [], 'writable_profiles': []}
                config = base / 'config.json'; config.write_text(json.dumps(cfg))
                entry = base / 'entry'; entry.touch()
                gitconfig = base / 'gitconfig'
                gitconfig.write_text('[user]\n name = Test\n email = test@example.invalid\n')
                env = dict(os.environ, HOME=str(home), GIT_CONFIG_GLOBAL=str(gitconfig),
                           GIT_CONFIG_NOSYSTEM='1', GIT_TERMINAL_PROMPT='0')
                for key in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE'):
                    env.pop(key, None)
                exists = False

                def capture(args, timeout=20, stdin=None):
                    nonlocal exists
                    args = list(map(str, args))
                    assigned = {}
                    if args[0] == 'env':
                        args = args[1:]
                        while args and '=' in args[0] and not args[0].startswith('-'):
                            key, value = args.pop(0).split('=', 1)
                            assigned[key] = value
                    if args[0] in ('git', 'gh'):
                        self.assertIs(stdin, subprocess.DEVNULL, args)
                        for word in create.NONINTERACTIVE:
                            key, value = word.split('=', 1)
                            self.assertEqual(assigned.get(key), value, args)
                    if args[0] == 'gh' and assigned.get('GH_HOST') == 'github.com':
                        command = args[1:]
                        if command[:2] == ['api', 'user']:
                            return 0, c.GITHUB_USER
                        if command[:2] == ['repo', 'view']:
                            return ((0, json.dumps({'name': 'demo', 'visibility': 'PRIVATE'})) if exists
                                    else (1, f"Could not resolve to a Repository with the name '{c.GITHUB_USER}/demo'"))
                        if command[:2] == ['repo', 'create']:
                            subprocess.run(['git', 'init', '--bare', '--quiet', str(remote / 'demo.git')],
                                           env=env, check=True)
                            subprocess.run(['git', '-C', str(home / 'dev/demo'), 'remote', 'add', 'origin',
                                            f'https://github.com/{c.GITHUB_USER}/demo.git'], env=env, check=True)
                            exists = True
                            return 0, ''
                    if args == ['sudo', '-n', 'true']:
                        return 0, ''
                    if args == ['sudo', '-n', str(entry), 'projects', 'add', 'demo', 'apply']:
                        cfg['repos'].append('demo'); config.write_text(json.dumps(cfg))
                        (home / 'dev/demo').mkdir(); (home / 'worktrees/demo').mkdir()
                        return 0, ''
                    if args[0] != 'git':
                        raise AssertionError('Unexpected process boundary: ' + repr(args))
                    if any(word in args for word in ('push', 'ls-remote')):
                        # Replace only the network transport. The stored/effective
                        # origin the product validates remains the real GitHub URL.
                        args = ['git', '-c', 'url.file://' + str(remote) + f'/.insteadOf=https://github.com/{c.GITHUB_USER}/', *args[1:]]
                    # Real Git runs with the product's own no-prompt environment and closed input.
                    result = subprocess.run(args, env={**env, **assigned}, stdin=stdin, capture_output=True,
                                            text=True, timeout=timeout)
                    return result.returncode, result.stdout.strip() or result.stderr.strip()

                state = home / '.local/state/om'
                with patch.object(c, 'HOME', home), patch.object(c, 'STATE', state), \
                     patch.object(c, 'CONFIG', config), patch.object(c, 'ENTRY', entry), \
                     patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                     patch.object(c, 'require_owner'), patch.object(c, 'require_host'), \
                     patch.object(c, 'capture', side_effect=capture), \
                     patch.object(create.om_context, 'inspect', return_value={'no_new_privileges': 0}), \
                     patch('om_project_contract.inspect', return_value=[]):
                    result = create.execute('create', 'demo', 'private', initialize)
                self.assertEqual(result['status'], 'complete', result)
                self.assertEqual((home / 'dev/demo/README.md').exists(), initialize == 'readme')
                git = ['git', '-C', str(home / 'dev/demo')]
                branch = subprocess.check_output([*git, 'symbolic-ref', 'HEAD'], env=env, text=True).strip()
                self.assertEqual(branch, 'refs/heads/main')
                if initialize == 'readme':
                    commits = subprocess.check_output([*git, 'rev-list', '--count', 'HEAD'], env=env, text=True).strip()
                    self.assertEqual(commits, '1')
                    tracking = subprocess.check_output([*git, 'rev-parse', '--abbrev-ref', '@{upstream}'], env=env, text=True).strip()
                    self.assertEqual(tracking, 'origin/main')
                records = list((state / 'reports').glob('project-create-demo-*.json'))
                self.assertEqual(len(records), 1)
                self.assertEqual(json.loads(records[0].read_text()), result)


class Unauthorised(http_server.BaseHTTPRequestHandler):
    """A Git HTTP server that only ever asks for a user name and password."""

    def do_GET(self):
        self.send_response(401)
        self.send_header('WWW-Authenticate', 'Basic realm="test"')
        self.send_header('Content-Length', '0')
        self.end_headers()

    def log_message(self, *args):
        pass


class NoPromptTests(unittest.TestCase):
    def test_a_credential_request_fails_at_once_instead_of_prompting(self):
        """Real Git through the product's own capture: no helper, no terminal, no askpass answers."""
        try:
            server = http_server.HTTPServer(('127.0.0.1', 0), Unauthorised)
        except OSError as exc:
            self.skipTest('no loopback listener here: ' + str(exc))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with tempfile.TemporaryDirectory() as tmp:
            gitconfig = Path(tmp) / 'gitconfig'
            gitconfig.write_text('[user]\n name = Test\n email = test@example.invalid\n')
            clean = {k: v for k, v in os.environ.items()
                     if not k.upper().startswith(('GIT_', 'SSH_ASKPASS')) and k.lower() not in
                     ('http_proxy', 'https_proxy', 'all_proxy')}
            clean.update(HOME=tmp, GIT_CONFIG_GLOBAL=str(gitconfig), GIT_CONFIG_NOSYSTEM='1', NO_PROXY='127.0.0.1')
            url = 'http://127.0.0.1:%d/j3w1/demo.git' % server.server_address[1]
            with patch.dict(os.environ, clean, clear=True):
                started = time.monotonic()
                rc, out = create._quiet(['git', 'ls-remote', url], timeout=30)
        self.assertNotEqual(rc, 0, out)
        self.assertNotIn('TimeoutExpired', out)
        self.assertLess(time.monotonic() - started, 20)
        self.assertRegex(out.lower(), r'username|password|authentication|terminal prompts disabled')


if __name__ == '__main__':
    unittest.main()
