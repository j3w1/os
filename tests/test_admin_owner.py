"""The owner-level family (X), mocked: owner.exec runs one command or script as the owner in a transient
om-admin unit (the CE ADMIN AGENT unit om_agent builds), with a consequence told to the owner first when
the command looks destructive; the unit's own exit settles it (exit 0 succeeds, a clean nonzero exit
fails, a kill or a timeout is unknown). Owner output is retained privately with resource/size bounds;
only its existing redacted tail reaches agents. Reconcile reads the unit's own result.
secrets.reveal sends a vault value to the owner's Telegram DM without it ever reaching the record.
The real admission core decides over a temporary store; systemd-run, systemctl, the vault and the
relay are replaced. No unit starts, nothing reaches the network."""
import contextlib
import io
import json
import os
import pathlib
import re
import stat
import subprocess
import unittest
from unittest.mock import Mock, patch

import support  # noqa: F401
from test_admin import AdminCase
from test_secrets_admission import v3
import om_admin as adm
import om_admin_capabilities as caps
import om_admin_exec as ex
import om_admin_families as families
import om_admin_fam_owner as fam
import om_agent
import om_context
import om_core as c
import om_secrets as s
import om_secrets_broker as broker
import om_telegram_relay as relay

INVOCATION = '0123456789abcdef0123456789abcdef'
SUCCESS = {'SERVICE_RESULT': 'success', 'EXIT_CODE': 'exited', 'EXIT_STATUS': '0'}
FAILURE = {'SERVICE_RESULT': 'exit-code', 'EXIT_CODE': 'exited', 'EXIT_STATUS': '1'}
FAKE_TOKEN = 'ghp_' + 'Z' * 36
DESTRUCTIVE = {
    f'rm -rf {c.HOME}/old-builds': 'a recursive delete',
    'rm -r ~/dev/unused-checkout': 'a recursive delete',
    'find . -name x; rm --recursive build': 'a recursive delete',
    'git push --force origin main': 'a force push or a remote branch delete',
    'git push origin --delete agent/old': 'a force push or a remote branch delete',
    'git push origin :agent/old': 'a force push or a remote branch delete',
    'git push origin +main': 'a force push or a remote branch delete',
    'git push -f origin agent/x': 'a force push or a remote branch delete',
    'git reset --hard origin/main': 'discarding local Git work',
    f'gh repo delete {c.GITHUB_USER}/scratch --yes': 'a repository delete, archive, rename or visibility change',
    f'gh repo edit {c.GITHUB_USER}/x --visibility public': 'a repository delete, archive, rename or visibility change',
    'gh secret delete NEON_API_KEY': 'deleting a GitHub release, secret, variable, ruleset or label',
    'psql "$DB" -c "DROP TABLE users"': 'dropping database data',
    'psql -c "truncate table events"': 'dropping database data',
    'mkfs.ext4 /dev/sdb1': 'formatting or writing a disk',
    'dd if=/dev/zero of=/dev/sda bs=1M': 'formatting or writing a disk',
    'sudo systemctl stop sshd': 'stopping remote access or the firewall',
    'sudo systemctl disable --now tailscaled': 'stopping remote access or the firewall',     # a flag before the unit
    'sudo service ssh stop': 'stopping remote access or the firewall',
    '  reboot': 'powering a machine off or rebooting it',
    'if x; then reboot; fi': 'powering a machine off or rebooting it',
    'sudo /sbin/reboot': 'powering a machine off or rebooting it',
    'sudo -u root reboot': 'powering a machine off or rebooting it',
    'nohup reboot': 'powering a machine off or rebooting it',
    'sudo bash -c "sudo reboot"': 'powering a machine off or rebooting it',
    'ssh -p 22 ce-edge reboot': 'powering a machine off or rebooting it',
    'su -c reboot root': 'powering a machine off or rebooting it',
    'runuser -u root -- reboot': 'powering a machine off or rebooting it',
    'timeout 5 shutdown -h now': 'powering a machine off or rebooting it',
    'sudo ufw disable': 'flushing the firewall',
    'nft flush ruleset': 'flushing the firewall',
    'iptables -F': 'flushing the firewall',
    'sudo tailscale down': 'leaving the tailnet',
    'sudo userdel olduser': 'removing or locking an account',
    f'sudo passwd -l {c.OWNER}': 'removing or locking an account',
    'sudo reboot': 'powering a machine off or rebooting it',
    'doctl compute droplet delete example-droplet': 'deleting a cloud resource',
    'sudo pacman -Rns nodejs': 'removing packages',
    # A reboot word where a command starts: the line's start, after a separator, sudo, exec or ssh HOST.
    'make && reboot': 'powering a machine off or rebooting it',
    'cd /; reboot': 'powering a machine off or rebooting it',
    'echo done; poweroff': 'powering a machine off or rebooting it',
    'sudo -n halt': 'powering a machine off or rebooting it',
    'ssh ce-edge sudo shutdown -h now': 'powering a machine off or rebooting it',
    'sudo systemctl kexec': 'powering a machine off or rebooting it',
    # A recursive delete outside scratch, or one that climbs out of it.
    f'rm -rf /tmp/build/../..{c.HOME}': 'a recursive delete',
    f'rm -rf /tmp/x {c.HOME}/dev/y': 'a recursive delete',
    'rm -rf /tmp': 'a recursive delete',
    f'find {c.HOME}/dev -name "*.o" -delete': 'a recursive delete',
    'find /tmp/../etc -delete': 'a recursive delete',
    'find . | xargs rm -rf': 'a recursive delete',
    f'gh api -X DELETE repos/{c.GITHUB_USER}/scratch/git/refs/heads/old': 'a GitHub API delete',
    f'gh api --method DELETE repos/{c.GITHUB_USER}/x/releases/1': 'a GitHub API delete',
    f'gh api --method=DELETE repos/{c.GITHUB_USER}/x/hooks/2': 'a GitHub API delete',
    'git branch -D agent/old': 'discarding local Git work',
    'git branch --delete --force agent/old': 'discarding local Git work',
    'git push --mirror backup': 'a force push or a remote branch delete',
}
ORDINARY = ('bash -c "echo reboot"', 'sudo -u root cat /var/run/reboot-required', 'man shutdown', 'gh issue list', f'ls -la {c.HOME}/dev', 'rm notes.txt', 'git push origin agent/fix-footer', 'git status',
            'cat /etc/hosts', 'sudo systemctl restart nginx', 'echo hello', 'git log --oneline -5',
            'tailscale status', 'pacman -Qi nodejs', 'systemctl status sshd', 'sudo service nginx stop',
            # a reboot word that is not a command: a path, an argument, a search
            'test -f /run/reboot-required && echo yes', 'cat /var/run/reboot-required', 'grep shutdown /var/log/syslog',
            'echo halt', 'journalctl -b -1 | grep -i reboot',
            # scratch: a recursive delete under /tmp, /var/tmp, the cache or $TMPDIR is housekeeping
            'rm -rf /tmp/om-build-1234', 'rm -rf /var/tmp/x', 'rm -r ~/.cache/pip', f'rm -rf {c.HOME}/.cache/uv',
            'rm -rf "$TMPDIR/x"', 'rm -rf ${HOME}/.cache/x', 'find /tmp/old -type f -delete',
            # the safe forms of the new patterns
            'git branch -d agent/merged', f'gh api repos/{c.GITHUB_USER}/x/issues', f'gh api -X POST repos/{c.GITHUB_USER}/x/issues')


class Systemd:
    """systemd as the owner family sees it: systemd-run accepted (or refused), an InvocationID to read
    back, and optionally a unit that finishes at once (its ExecStopPost settles before launch reads on)."""

    def __init__(self):
        self.argvs, self.rc, self.finish = [], 0, None

    def __call__(self, argv, timeout=60, stdin=b''):
        self.argvs.append(list(argv))
        if argv[:2] == ['systemctl', 'show']:
            return 0, (INVOCATION + '\n').encode(), b''
        if argv and argv[0] == 'systemd-run':
            if self.rc:
                return self.rc, b'', b'Failed to start transient service unit: boom\n'
            if self.finish:
                self.finish(argv)
        return 0, b'', b''


def props(argv):
    return [a[len('--property='):] for a in argv if a.startswith('--property=')]


def command(argv):
    return argv[argv.index('--') + 1:]


class Case(AdminCase):
    def setUp(self):
        super().setUp()
        self.runner = Systemd()
        self.admin.runner = self.runner
        real_wait = fam.wait
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(fam.shutil, 'which', side_effect=self.which))
        # A request answers after at most WAIT_S; here at once, with whatever the unit has settled by then.
        stack.enter_context(patch.object(fam, 'wait', side_effect=lambda admin, op_id, unit, **kwargs:
                                         real_wait(admin, op_id, unit, seconds=0, sleep=lambda t: None)))
        # pacman's lock is this machine's: a test says whether a package transaction holds it.
        self.pacman_lock = self.tmp / 'pacman/db.lck'
        stack.enter_context(patch.object(adm, 'PACMAN_LOCK', self.pacman_lock))
        self.path = {'gh', 'git', 'ls', 'echo', 'sudo'}
        self.set_up()

    def which(self, tool, path=None):
        return '/usr/bin/' + tool if tool in self.path else None

    def instruct(self, capability, args, source=None, client_ref=None):
        """Hermes's request on the owner's message: the action is named by a client_ref derived from it
        (a retry reuses it), unless the test names one (a deliberate repeat takes a new one)."""
        req = {'v': 3, 'capability': capability, 'args': args, 'source': source or {'kind': 'telegram'}}
        return self.ask(dict(req, client_ref=client_ref) if client_ref is not None else req)

    def run_owner(self, args, source=None, client_ref=None):
        return self.instruct('owner.exec', args, source, client_ref)

    def hold_pacman_lock(self):
        self.pacman_lock.parent.mkdir(exist_ok=True)
        self.pacman_lock.write_text('')

    def unit_argv(self):
        [argv] = [a for a in self.launches() if any(w.startswith('--unit=' + fam.UNIT) for w in a)]
        return argv

    def settle(self, op_id, output='', **environ):
        _, log = fam.paths(self.admin, op_id)
        if output:
            log.write_text(output)
        return fam.settle(op_id, 1, environ=environ, admin=self.admin)

    def finishes(self, output='', **environ):
        """The unit finishes before launch looks again: its ExecStopPost settles it."""
        def finish(argv):
            unit = next(w for w in argv if w.startswith('--unit='))[len('--unit=' + fam.UNIT):]
            self.settle('op-' + unit, output, **(environ or SUCCESS))
        self.runner.finish = finish


# ---------- planning ----------

class PlanTests(unittest.TestCase):
    CTX = {'projects': {'os'}, 'policy': {}}

    def test_owner_exec_takes_exactly_one_of_argv_or_script(self):
        cap = caps.get('owner.exec')
        cap.validate({'argv': ['gh', 'issue', 'list']}, self.CTX)
        cap.validate({'script': 'echo hi', 'as': 'root', 'cwd': f'{c.HOME}/dev', 'timeout_minutes': 5}, self.CTX)
        for args, code in (({}, 'shape'), ({'argv': ['x'], 'script': 'y'}, 'shape'),
                           ({'argv': ['x', 'a\x00b']}, 'format'), ({'argv': ['x'], 'as': 'admin'}, 'choice'),
                           ({'script': 'x', 'cwd': f'{c.HOME}/../etc'}, 'format'),
                           ({'script': 'x', 'timeout_minutes': 999}, 'range')):
            with self.subTest(args), self.assertRaises(caps.Invalid) as e:
                cap.validate(args, self.CTX)
            if code != 'range':
                self.assertEqual(e.exception.code, code)

    def test_credential_shaped_text_never_enters_the_record_as_a_command(self):
        # The record keeps the command: a value is read inside it (omctl secrets get), never written in it.
        cap = caps.get('owner.exec')
        for argv in (['curl', '-H', 'Authorization: Bearer ' + 'x' * 30, 'https://api.example.com'],
                     ['gh', 'auth', 'login', '--with-token', FAKE_TOKEN],
                     ['env', 'NEON_API_KEY=napi_' + 'a' * 60, 'neonctl', 'projects', 'list']):
            with self.subTest(argv[:2]), self.assertRaises(caps.Invalid) as e:
                cap.validate({'argv': argv}, self.CTX)
            self.assertEqual(e.exception.code, 'secret_shaped')
            self.assertNotIn('x' * 30, str(e.exception))
        with self.assertRaises(caps.Invalid) as e:       # a script is text: the same rule holds for it
            cap.validate({'script': 'gh auth login --with-token <<< ' + FAKE_TOKEN}, self.CTX)
        self.assertEqual(e.exception.code, 'secret_shaped')
        for argv in (['gh', 'auth', 'token'], ['git', 'push', 'origin', 'agent/x'], ['omctl', 'secrets', 'get', 'x']):
            with self.subTest(argv):
                cap.validate({'argv': argv}, self.CTX)
        # The way the guide says to do it: the value read inside the command, never written in it.
        for script in ('TOKEN="$(omctl secrets get vercel VERCEL_TOKEN)" vercel ls',
                       'export NEON_API_KEY="$(omctl secrets get neon NEON_API_KEY)"; neonctl projects list',
                       'curl -H "Authorization: Bearer $TOKEN" https://api.example.com'):
            with self.subTest(script[:30]):
                cap.validate({'script': script}, self.CTX)
        with self.assertRaises(caps.Invalid):
            cap.validate({'script': 'TOKEN=abc123def456ghi789jkl vercel ls'}, self.CTX)

    def test_a_destructive_command_needs_its_consequence(self):
        for text, what in DESTRUCTIVE.items():
            for args in ({'script': text}, {'argv': text.split()}):
                with self.subTest(text, form=sorted(args)[0]):
                    with self.assertRaises(families.PlanError) as e:
                        fam.plan_exec(args, self.CTX)
                    self.assertEqual(e.exception.code, 'consequence')
                    self.assertIn(what, str(e.exception))
                    facts = fam.plan_exec(dict(args, consequence='The old builds are gone for good.'), self.CTX)
                    self.assertIn(what, facts['destructive'])

    def test_an_ordinary_command_needs_no_consequence(self):
        for text in ORDINARY:
            with self.subTest(text):
                facts = fam.plan_exec({'script': text}, self.CTX)
                self.assertEqual(facts, {'as': 'owner', 'destructive': [], 'cwd': str(c.HOME),
                                         'minutes': fam.DEFAULT_MINUTES})
        facts = fam.plan_exec({'argv': ['ls'], 'as': 'root', 'cwd': '/srv', 'timeout_minutes': 5}, self.CTX)
        self.assertEqual((facts['as'], facts['cwd'], facts['minutes']), ('root', '/srv', 5))

# ---------- the unit ----------

class UnitTests(Case):
    def test_the_unit_is_the_om_admin_agent_unit_as_the_owner(self):
        op = {'id': 'op-0123456789ab', 'capability': 'owner.exec'}
        argv = fam.unit_argv(self.admin, op, ['gh', 'issue', 'list'], cwd=f'{c.HOME}/dev', minutes=45)
        unit = 'om-admin-0123456789ab'
        for flag in ('--no-block', '--collect', '--unit=' + unit, f'--uid={c.OWNER}', f'--gid={c.OWNER}', '--slice=om-workloads.slice',
                     f'--working-directory={c.HOME}/dev', '--service-type=exec', '--expand-environment=no',
                     '--description=CE ADMIN AGENT owner.exec'):
            self.assertIn(flag, argv)
        for interactive in ('--pty', '--wait', '--pipe'):
            self.assertNotIn(interactive, argv)
        p = props(argv)
        for prop in om_agent.admin_props():          # the very unit `agents admin` starts: unconfined by design
            self.assertIn(prop, p)
        self.assertIn('NoNewPrivileges=no', p)
        self.assertEqual([x for x in p if x.startswith('RuntimeMaxSec=')], ['RuntimeMaxSec=' + str(45 * 60)])
        _, log = fam.paths(self.admin, op['id'])
        self.assertIn('StandardInput=null', p)
        self.assertIn('StandardOutput=append:' + str(log), p)
        self.assertIn('StandardError=append:' + str(log), p)
        for env in ('OM_CONTEXT=admin', 'OM_ADMIN_AGENT=1', 'OM_AGENT_UNIT=' + unit, 'OM_ADMIN_OP=' + op['id'],
                    'HOME=' + str(c.HOME)):
            self.assertIn('--setenv=' + env, argv)
        self.assertFalse([a for a in argv if a.startswith('--setenv=OM_AGENT_REPO=')], 'it belongs to no project')
        self.assertEqual(command(argv), ['gh', 'issue', 'list'])
        # The same builder `agents admin` uses, so the unit is what om_context recognizes.
        built = om_agent.unit_argv(unit, 'owner.exec', None, f'{c.HOME}/dev', admin=True,
                                   options=('--no-block', '--service-type=exec', '--expand-environment=no'),
                                   props=[x for x in p if x not in om_agent.admin_props() and not x.startswith(
                                       ('ExecStartPre=', 'BindPaths=')) and not ('om-owner-pts' in x)],
                                   env={'OM_ADMIN_OP': op['id']})
        self.assertEqual(built, argv[:argv.index('--')])

    def test_the_unit_is_classified_as_the_full_owner_privilege_admin_agent(self):
        cgroup = '0::/om.slice/om-workloads.slice/om-admin-0123456789ab.service'
        self.assertEqual(om_context.classify(cgroup, 0, 1000), 'CE ADMIN AGENT — FULL OWNER PRIVILEGE')
        self.assertEqual(om_context.classify(cgroup, 1, 1000), 'CE ADMIN AGENT — BROKEN (NNP set; sudo cannot work)')
        mode = om_context.classify(cgroup, 0, 1000)
        self.assertIn(mode, s.OWNER_MODES)            # omctl secrets get works in owner.exec
        self.assertIn(mode, broker.OWNER_MODES)
        self.assertEqual(broker.audiences(mode), {s.CODING, s.ADMIN})
        self.assertNotIn('CE GOVERNED', mode)
        self.assertNotIn('SANDBOX', mode)

    def test_the_settle_runs_as_root_under_an_empty_environment_with_only_the_unit_results(self):
        op = {'id': 'op-0123456789ab', 'capability': 'owner.exec'}
        argv = fam.unit_argv(self.admin, op, ['true'], cwd=str(c.HOME), minutes=1)
        [settle] = [x for x in props(argv) if x.startswith('ExecStopPost=+')]
        words = settle[len('ExecStopPost=+'):].split(' ')
        self.assertEqual(words[:3], ['/usr/bin/env', '-i', 'PATH=/usr/bin'])
        self.assertEqual(words[words.index('/usr/bin/python3'):], ['/usr/bin/python3', '-I',
                                                                  str(c.INSTALLED / 'lib/om_admin_fam_owner.py'),
                                                                  'settle', op['id'], '1'])
        before = words[:words.index('/usr/bin/python3')]
        self.assertEqual(sorted(w.split('=', 1)[0] for w in before[2:]),
                         ['EXIT_CODE', 'EXIT_STATUS', 'LANG', 'PATH', 'SERVICE_RESULT'])
        for leaked in ('HOME', 'XDG_', 'GIT_', 'CLAUDE_', 'OM_'):
            self.assertFalse([w for w in before if w.startswith(leaked)], leaked)

    def test_env_dash_i_passes_on_only_what_it_names(self):
        expanded = [re.sub(r'\$\{(\w+)\}', lambda m: {'SERVICE_RESULT': 'timeout', 'EXIT_CODE': 'killed',
                                                      'EXIT_STATUS': 'TERM'}[m.group(1)], w) for w in fam.SETTLE_ENV]
        dirty = {'HOME': str(c.HOME), 'PATH': f'{c.HOME}/.local/bin:/usr/bin', 'XDG_CONFIG_HOME': f'{c.HOME}/.config',
                 'GIT_CONFIG_GLOBAL': f'{c.HOME}/.gitconfig', 'CLAUDE_CONFIG_DIR': f'{c.HOME}/.local/state/claude'}
        out = subprocess.run(expanded + ['/usr/bin/env'], env=dirty, capture_output=True, text=True, timeout=10).stdout
        self.assertEqual(dict(line.split('=', 1) for line in out.splitlines()),
                         {'PATH': '/usr/bin', 'LANG': 'C.UTF-8', 'SERVICE_RESULT': 'timeout', 'EXIT_CODE': 'killed',
                          'EXIT_STATUS': 'TERM'})


# ---------- launch ----------

class LaunchTests(Case):
    def test_a_request_records_one_step_and_starts_one_unit(self):
        reply = self.run_owner({'argv': ['gh', 'issue', 'list']})
        self.assertEqual(reply['run'], 'running')
        op = self.store.read(reply['op']['id'])
        unit = fam.UNIT + op['id'][3:] + '.service'
        self.assertEqual(reply['unit'], unit)
        self.assertEqual(len(self.launches()), 1)
        self.assertEqual(command(self.unit_argv()), ['gh', 'issue', 'list'])
        self.assertEqual([(x['n'], x['unit'], x['state'], x['invocation_id']) for x in op['steps']],
                         [(1, unit, 'running', INVOCATION)])
        self.assertEqual([h['state'] for h in op['history']], ['requested', 'planned', 'starting', 'running'])
        self.assertNotIn('notice', op)                 # an ordinary command tells nobody anything first
        self.assertEqual(self.relay.notices(), [])

    def test_a_quick_command_answers_with_its_settled_result(self):
        self.finishes('3 open issues\n')
        reply = self.run_owner({'argv': ['gh', 'issue', 'list']})
        self.assertEqual((reply['run'], reply['op']['state']), ('settled', 'succeeded'))
        self.assertEqual(reply['result']['data']['output_tail'], '3 open issues\n')

    def test_a_script_reaches_the_unit_on_stdin_from_a_root_only_file_never_in_argv(self):
        script = 'cd ~/dev && echo synthetic-script-marker && gh pr list'
        for who, head in (('owner', list(fam.BASH)), ('root', ['sudo', '-n', *fam.BASH])):
            with self.subTest(who):
                self.runner.argvs.clear()
                reply = self.run_owner({'script': script, 'as': who})
                argv = self.unit_argv()
                self.assertEqual(command(argv), head)
                self.assertFalse([a for a in argv if 'synthetic-script-marker' in a])
                staged, _ = fam.paths(self.admin, reply['op']['id'])
                self.assertIn('StandardInput=file:' + str(staged), props(argv))
                op = self.store.read(reply['op']['id'])
                self.assertEqual(staged.read_text(), fam.EXEC_SCRIPT % {'script': script,
                                                                        'marker': "'" + op['exec_marker'] + "'"})
                self.assertEqual(stat.S_IMODE(staged.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(fam.folder(self.admin).stat().st_mode), 0o700)
                self.assertNotIn('synthetic-script-marker', json.dumps(reply))

    def run_staged(self, script):
        """#384: the staged owner.exec script, run by bash -s from its seekable root-only file as the unit runs it,
        with stdout and stderr appended to the operation's log; then the unit's settle on exit 0."""
        op_id = self.run_owner({'script': script})['op']['id']
        staged, log = fam.paths(self.admin, op_id)
        with open(staged, 'rb') as stdin, open(log, 'ab') as out:
            p = subprocess.run(list(fam.BASH), stdin=stdin, stdout=out, stderr=out, cwd=self.tmp, timeout=60,
                               env={'PATH': '/usr/bin:/bin', 'HOME': str(self.tmp), 'LANG': 'C.UTF-8'})
        self.assertEqual(p.returncode, 0, log.read_text())
        ran = log.read_bytes()
        return fam.settle(op_id, 1, environ=SUCCESS, admin=self.admin), ran, self.admin.result(op_id, 1)

    def test_a_command_that_reads_stdin_never_swallows_the_rest_of_the_script(self):
        later = self.tmp / 'later-line-ran'
        op, ran, result = self.run_staged('echo first\ncat >/dev/null\necho second\ntouch ' + str(later) + '\n')
        self.assertTrue(later.exists(), 'cat consumed the rest of the script: ' + ran.decode()[-300:])
        self.assertEqual((op['state'], op['verdict']), ('succeeded', 'exit 0'))
        self.assertEqual(result['data']['output_tail'], 'first\nsecond\n', 'the completion marker is not output')

    def test_exit_0_without_the_completion_marker_is_never_success(self):
        """A script that ends early (bash at EOF after a truncated read, or an exit before its last line) exits 0
        without reaching its end, and one that redirects the shell's own output hides the marker: what it did is
        unknown, never success. ADMIN.md tells callers both (#384)."""
        for name, script in (('exit 0 before the last line', 'echo first\nexit 0\necho never\n'),
                             ('a forged marker without the nonce', 'printf "\\nom-owner-exec-complete x\\n"\nexit 0\n'),
                             ("the shell's own output redirected", 'echo first\nexec >/dev/null\necho second\n')):
            with self.subTest(name):
                op, ran, result = self.run_staged(script)
                self.assertEqual(op['state'], 'unknown', ran.decode()[-300:])
                self.assertIn('did not reach its last line', op['verdict'])
                self.assertFalse(result['ok'])
        guide = ' '.join((pathlib.Path(__file__).resolve().parents[1] / 'docs/run/ADMIN.md').read_text().split())
        self.assertIn("The script must run to its last line; do not exit 0 early and do not redirect the shell's own "
                      'output.', guide, 'callers read both rules before writing a script')
        op_id = self.run_owner({'script': 'echo hi'}, client_ref='settled-with-no-log')['op']['id']
        self.assertEqual(self.settle(op_id, **SUCCESS)['state'], 'unknown', 'an empty log proves nothing ran')

    def test_argv_as_root_goes_through_sudo_and_never_through_a_shell(self):
        self.run_owner({'argv': ['ls', '-la', '/root; echo pwned'], 'as': 'root'})
        self.assertEqual(command(self.unit_argv()), ['sudo', '-n', '--', 'ls', '-la', '/root; echo pwned'])
        self.assertIn('StandardInput=null', props(self.unit_argv()))

    def test_a_consequence_reaches_the_owner_before_the_unit_starts(self):
        order, relay_ = [], self.admin.relay

        def watching(req):
            if req['op'] == 'notice.send':
                order.append(('notice', len(self.launches())))
            return relay_(req)
        with patch.object(self.admin, 'relay', watching):
            reply = self.run_owner({'script': f'rm -rf {c.HOME}/old-builds', 'consequence': 'The old builds are deleted.'})
        self.assertEqual(order, [('notice', 0)])
        [notice] = self.relay.notices()
        self.assertEqual(notice['dedupe_key'], 'op:' + reply['op']['id'])
        self.assertIn('The old builds are deleted.', notice['text_html'])
        self.assertEqual(self.store.read(reply['op']['id'])['plan']['facts']['destructive'], ['a recursive delete'])
        self.assertEqual(len(self.launches()), 1)

    def test_a_destructive_command_without_its_consequence_starts_nothing(self):
        with self.assertRaises(adm.Refusal) as e:
            self.run_owner({'argv': ['git', 'push', '--force', 'origin', 'main']})
        self.assertEqual(e.exception.code, 'consequence')
        self.assertEqual((self.store.list(), self.launches()), ([], []))

    def test_a_command_not_on_the_owners_path_is_refused_and_leaves_nothing_holding_the_instruction(self):
        with self.assertRaises(adm.Refusal) as e:
            self.run_owner({'argv': ['nosuchtool', 'x']})
        self.assertEqual(e.exception.code, 'command')
        self.assertEqual(self.launches(), [])
        # Refused before it started: no record, or one that says it ended with no effect, never one left
        # open (an open record answers every retry of this instruction as a duplicate that never runs).
        self.assertEqual([o['state'] for o in self.store.list() if o['state'] not in ('failed', 'rejected', 'interrupted')],
                         [])
        self.path.add('nosuchtool')                         # once it is installed, the same instruction runs
        retry = self.run_owner({'argv': ['nosuchtool', 'x']})
        self.assertFalse(retry.get('duplicate', False))
        self.assertEqual(len(self.launches()), 1)

    def test_a_unit_that_does_not_start_leaves_the_operation_failed_and_nothing_staged(self):
        self.runner.rc = 1
        reply = self.run_owner({'script': 'echo hi'})
        self.assertEqual(reply['run'], 'failed')
        op = self.store.read(reply['op']['id'])
        self.assertEqual((op['state'], op['steps'][0]['state']), ('failed', 'failed'))
        self.assertIn('systemd-run did not start', op['verdict'])
        self.assertIn('boom', op['verdict'])
        for path in fam.paths(self.admin, op['id']):
            self.assertFalse(path.exists())
        self.runner.rc = 0                                  # failed with no effect: the same instruction may run again
        again = self.run_owner({'script': 'echo hi'})
        self.assertNotEqual(again['op']['id'], op['id'])
        self.assertEqual(again['run'], 'running')

    def test_a_lost_reply_finds_the_running_command_instead_of_starting_it_twice(self):
        first = self.run_owner({'argv': ['gh', 'issue', 'list']})
        second = self.run_owner({'argv': ['gh', 'issue', 'list']})
        self.assertEqual((second['op']['id'], second['duplicate']), (first['op']['id'], True))
        self.assertEqual(len(self.launches()), 1)
        # Even a deliberate repeat (a new client_ref) never doubles a command that is still running.
        again = self.run_owner({'argv': ['gh', 'issue', 'list']}, client_ref='list-issues-again')
        self.assertEqual((again['op']['id'], again['duplicate']), (first['op']['id'], True))
        self.assertEqual(len(self.launches()), 1)
        self.settle(first['op']['id'], '3 open issues\n', **SUCCESS)
        retry = self.run_owner({'argv': ['gh', 'issue', 'list']})        # the lost reply, after it finished
        self.assertEqual((retry['op']['id'], retry['duplicate']), (first['op']['id'], True))
        self.assertEqual(retry['result']['data']['output_tail'], '3 open issues\n', 'the retry learns what it did')
        self.assertEqual(len(self.launches()), 1)
        repeat = self.run_owner({'argv': ['gh', 'issue', 'list']}, client_ref='list-issues-again')
        self.assertNotEqual(repeat['op']['id'], first['op']['id'])         # asked again on purpose: it runs again
        self.assertFalse(repeat.get('duplicate', False))
        self.assertEqual(len(self.launches()), 2)

    def stops(self):
        return [a for a in self.runner.argvs if a[:2] == ['systemctl', 'stop']]

    def test_a_cancel_or_a_stop_of_all_administration_stops_the_unit_and_its_outcome_is_unknown_until_read(self):
        first = self.run_owner({'argv': ['gh', 'issue', 'list']})['op']['id']
        reply = self.admin.stop('telegram-owner', '/os_stop')
        self.assertNotIn('left_running', reply)
        self.assertEqual(self.store.read(first)['state'], 'cancel-requested')
        self.assertEqual(self.stops(), [['systemctl', 'stop', '--no-block', fam.UNIT + first[3:] + '.service']])
        self.assertEqual(self.settle(first, SERVICE_RESULT='signal', EXIT_CODE='killed', EXIT_STATUS='TERM')['state'],
                         'unknown', 'stopped mid-way: what it did is read back, never assumed')
        self.admin.resume('telegram-owner', '/om_resume')
        second = self.run_owner({'argv': ['git', 'status']})['op']['id']
        self.admin.cancel(second, self.hermes())
        self.assertEqual(self.stops()[-1], ['systemctl', 'stop', '--no-block', fam.UNIT + second[3:] + '.service'])
        self.assertEqual(self.settle(second, SERVICE_RESULT='signal', EXIT_CODE='killed', EXIT_STATUS='TERM')['state'],
                         'unknown')
        third = self.run_owner({'argv': ['ls']})['op']['id']
        self.admin.cancel(third, self.hermes())
        self.assertEqual(self.settle(third, **SUCCESS)['state'], 'completed-after-cancel', 'it finished before the stop')

    def test_a_package_transaction_is_never_killed_by_a_stop_or_a_cancel(self):
        first = self.run_owner({'script': 'sudo pacman -Syu --noconfirm', 'as': 'owner'})['op']['id']
        self.hold_pacman_lock()
        reply = self.admin.stop('telegram-owner', '/os_stop')
        self.assertEqual(reply['left_running'], [first])
        self.assertEqual(self.stops(), [])
        record = self.store.read(first)
        self.assertEqual(record['state'], 'cancel-requested')
        self.assertIn('pacman', record['cancel']['left_running'])
        self.assertIn('stop: /os_stop', record['cancel']['reason'])          # the stop's own record is kept
        self.assertEqual(self.settle(first, '\n' + record['exec_marker'] + '\n', **SUCCESS)['state'],
                         'completed-after-cancel')
        self.admin.resume('telegram-owner', '/om_resume')
        second = self.run_owner({'argv': ['git', 'status']})['op']['id']
        self.assertEqual(self.admin.cancel(second, self.hermes())['state'], 'cancel-requested')
        self.assertEqual(self.stops(), [])
        self.assertIn('pacman', self.store.read(second)['cancel']['left_running'])
        self.pacman_lock.unlink()                       # the transaction ended: the next stop stops the unit
        self.assertNotIn('left_running', self.admin.stop('telegram-owner', '/os_stop'))
        self.assertEqual(self.stops(), [['systemctl', 'stop', '--no-block', fam.UNIT + second[3:] + '.service']])


# ---------- settle ----------

class SettleTests(Case):
    def started(self, args=None):
        return self.run_owner(args or {'argv': ['gh', 'issue', 'list']})['op']['id']

    def test_full_output_is_redacted_and_private_without_changing_the_agent_result(self):
        from om_redact import sanitize
        op_id = self.started()
        output = ('head-marker\n' + FAKE_TOKEN + '\n' + 'ordinary output\n' * 6000
                  + '-----BEGIN PRIVATE KEY-----\nprivate material\n-----END PRIVATE KEY-----\n'
                  + 'Authorization: Bearer ' + 'y' * 30 + '\ntail-marker\n')
        raw = fam.paths(self.admin, op_id)[1]
        raw.write_text(output)
        expected_tail = fam.output_tail(raw)
        op = fam.settle(op_id, 1, environ=SUCCESS, admin=self.admin)
        meta = op['output_log']
        saved = pathlib.Path(meta['path'])
        self.assertEqual(saved.parent, self.store.ops)
        self.assertEqual(saved.read_bytes(), sanitize(output)[0].encode())
        self.assertEqual(meta['bytes'], saved.stat().st_size)
        self.assertEqual(meta['omitted_bytes'], 0)
        self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o600)
        self.assertEqual((saved.stat().st_uid, saved.stat().st_gid),
                         (self.store.path_of(op_id).stat().st_uid, self.store.path_of(op_id).stat().st_gid))
        result = self.admin.result(op_id, 1)
        self.assertEqual((result['data']['output_tail'], result['native']['output_bytes']), expected_tail)
        self.assertEqual(set(result['data']), {'output_tail'})
        self.assertEqual(set(result['native']), {'unit', 'invocation_id', 'service_result', 'exit_code',
                                                'exit_status', 'output_bytes'})
        self.assertNotIn('output_log', self.admin.view(op))
        self.assertFalse(raw.exists())

    def test_saved_output_cap_keeps_first_and_last_redacted_bytes_and_counts_the_cut(self):
        from om_redact import sanitize
        op_id = self.started()
        output = 'head-marker\n' + ('ordinary output\n' * 200) + FAKE_TOKEN + '\ntail-marker\n'
        clean = sanitize(output)[0].encode()
        with patch.object(fam, 'OUTPUT_LOG_BYTES', 1024, create=True):
            op = self.settle(op_id, output, **FAILURE)
        meta = op['output_log']
        saved = pathlib.Path(meta['path']).read_bytes()
        self.assertLessEqual(len(saved), 1024)
        self.assertTrue(saved.startswith(b'head-marker\n'))
        self.assertTrue(saved.endswith(b'tail-marker\n'))
        marker = re.search(rb'\n\[CE output: (\d+) redacted bytes omitted from the middle\]\n', saved)
        self.assertIsNotNone(marker)
        self.assertEqual(int(marker[1]), meta['omitted_bytes'])
        self.assertEqual(len(clean) - (len(saved) - len(marker[0])), meta['omitted_bytes'])
        self.assertEqual(meta['bytes'], len(saved))
        self.assertNotIn(FAKE_TOKEN.encode(), saved)
        self.assertEqual(op['state'], 'failed')

    def test_retained_output_survives_a_settle_failure(self):
        op_id = self.started()
        with patch.object(self.admin, 'settle', side_effect=RuntimeError('store')), self.assertRaises(RuntimeError):
            self.settle(op_id, 'diagnostic output\n' + FAKE_TOKEN + '\n', **SUCCESS)
        saved = pathlib.Path(self.store.read(op_id)['output_log']['path'])
        self.assertIn('diagnostic output', saved.read_text())
        self.assertNotIn(FAKE_TOKEN, saved.read_text())

    def test_retention_write_failure_deletes_raw_input_and_settles_the_real_outcome(self):
        import om_admin_store as st
        op_id = self.started({'script': 'echo diagnostic'})
        script, raw = fam.paths(self.admin, op_id)
        raw.write_text('diagnostic output\n')
        original = st.write_atomic
        def write(path, data, *args, **kwargs):
            if path.name.endswith('.output.log'):
                raise OSError('disk full; sensitive detail must not be persisted')
            return original(path, data, *args, **kwargs)
        # Supply the script's nonce so this test checks the native successful outcome.
        raw.write_text(raw.read_text() + '\n' + self.store.read(op_id)['exec_marker'] + '\n')
        with patch.object(st, 'write_atomic', side_effect=write):
            op = fam.settle(op_id, 1, environ=SUCCESS, admin=self.admin)
        self.assertFalse(raw.exists() or script.exists())
        self.assertEqual(op['state'], 'succeeded')
        self.assertEqual(op['output_log'], {'error': 'OSError'})

    def test_redaction_timeout_does_not_prevent_settlement_or_raw_cleanup(self):
        op_id = self.started()
        raw = fam.paths(self.admin, op_id)[1]
        raw.write_text('diagnostic output\n')
        with patch.object(fam.subprocess, 'run', side_effect=subprocess.TimeoutExpired('redact-output', 10)) as run:
            op = fam.settle(op_id, 1, environ=FAILURE, admin=self.admin)
        self.assertEqual(op['state'], 'failed')
        self.assertEqual(op['output_log'], {'error': 'timeout'})
        self.assertFalse(raw.exists())
        self.assertEqual(run.call_args.kwargs['timeout'], 10)
        self.assertEqual(run.call_args.kwargs['env'], {'PATH': '/usr/bin', 'LANG': 'C.UTF-8'})

    def test_large_sparse_output_hits_the_child_memory_budget_and_still_settles(self):
        op_id = self.started()
        raw = fam.paths(self.admin, op_id)[1]
        with raw.open('wb') as stream:
            stream.truncate(1024 * 1024 * 1024)
        op = fam.settle(op_id, 1, environ=SUCCESS, admin=self.admin)
        self.assertEqual(op['state'], 'succeeded')
        self.assertEqual(op['output_log'], {'error': 'MemoryError'})
        self.assertFalse(raw.exists())

    def test_raw_input_is_removed_even_if_recording_retention_metadata_fails(self):
        op_id = self.started({'script': 'echo diagnostic'})
        script, raw = fam.paths(self.admin, op_id)
        raw.write_text('diagnostic output\n')
        with patch.object(self.store, 'update', side_effect=OSError('disk full')), self.assertRaises(OSError):
            fam.settle(op_id, 1, environ=SUCCESS, admin=self.admin)
        self.assertFalse(raw.exists() or script.exists())

    def test_raw_input_is_deleted_before_the_operation_is_settled(self):
        op_id = self.started({'script': 'echo diagnostic'})
        script, raw = fam.paths(self.admin, op_id)
        raw.write_text('diagnostic output\n')
        original = self.admin.settle
        def settle(*args, **kwargs):
            self.assertFalse(raw.exists() or script.exists())
            return original(*args, **kwargs)
        with patch.object(self.admin, 'settle', side_effect=settle):
            fam.settle(op_id, 1, environ=FAILURE, admin=self.admin)

    def test_private_key_and_token_spanning_the_cut_are_redacted_before_truncation(self):
        op_id = self.started()
        output = ('head-marker\n-----BEGIN PRIVATE KEY-----\n' + 'private-key-material\n' * 100
                  + '-----END PRIVATE KEY-----\n' + 'ghp_' + 'Z' * 2000 + '\n'
                  + 'ordinary output\n' * 100 + 'tail-marker\n')
        with patch.object(fam, 'OUTPUT_LOG_BYTES', 256):
            op = self.settle(op_id, output, **SUCCESS)
        saved = pathlib.Path(op['output_log']['path']).read_text()
        self.assertTrue(saved.startswith('head-marker\n[REDACTED PRIVATE KEY BLOCK]\n[REDACTED TOKEN]\n'))
        self.assertTrue(saved.endswith('tail-marker\n'))
        self.assertIn('omitted from the middle', saved)
        self.assertNotIn('private-key-material', saved)
        self.assertNotIn('Z' * 16, saved)

    def test_cap_is_sixteen_mib_and_applies_after_redaction_expands_utf8_output(self):
        self.assertEqual(fam.OUTPUT_LOG_BYTES, 16 * 1024 * 1024)
        op_id = self.started()
        output = 'head-marker\n' + '\x00é\n' * 80 + 'tail-marker\n'
        with patch.object(fam, 'OUTPUT_LOG_BYTES', 256):
            op = self.settle(op_id, output, **SUCCESS)
        saved = pathlib.Path(op['output_log']['path']).read_bytes()
        self.assertLessEqual(len(saved), 256)
        self.assertTrue(saved.decode('utf-8').startswith('head-marker\n'))
        self.assertTrue(saved.endswith(b'tail-marker\n'))
        self.assertNotIn(b'\x00', saved)

    def test_unknown_empty_and_invalid_utf8_outputs_are_retained(self):
        for n, output in enumerate((b'', b'head\n\xff\ntail\n')):
            with self.subTest(output=output):
                op_id = self.started({'argv': ['echo', str(n)]})
                fam.paths(self.admin, op_id)[1].write_bytes(output)
                op = fam.settle(op_id, 1, environ={'SERVICE_RESULT': 'timeout'}, admin=self.admin)
                saved = pathlib.Path(op['output_log']['path'])
                self.assertEqual(saved.read_text(), output.decode('utf-8', 'replace'))
                self.assertEqual(op['state'], 'unknown')

    def test_exit_0_succeeds_with_a_redacted_tail_and_the_log_is_deleted(self):
        op_id = self.started()
        output = 'token: ' + FAKE_TOKEN + '\nAuthorization: Bearer ' + 'y' * 30 + '\nall done\n'
        op = self.settle(op_id, output, **SUCCESS)
        self.assertEqual((op['state'], op['verdict']), ('succeeded', 'exit 0'))
        result = self.admin.result(op_id, 1)
        self.assertEqual(result['native']['unit'], fam.UNIT + op_id[3:] + '.service')
        self.assertEqual(result['native']['invocation_id'], INVOCATION)
        self.assertEqual((result['native']['service_result'], result['native']['exit_status']), ('success', '0'))
        self.assertEqual(result['native']['output_bytes'], len(output))
        tail = result['data']['output_tail']
        self.assertIn('all done', tail)
        self.assertIn('[REDACTED', tail)
        for where in (json.dumps(result), json.dumps(self.store.read(op_id)), (self.store.ops / (op_id + '.json')).read_text()):
            self.assertNotIn(FAKE_TOKEN, where)
            self.assertNotIn('y' * 30, where)
        for path in fam.paths(self.admin, op_id):
            self.assertFalse(path.exists())
        self.assertFalse((fam.folder(self.admin) / (op_id[3:] + '-1')).exists())

    def test_a_clean_nonzero_exit_is_a_failure(self):
        for environ, words in (({'SERVICE_RESULT': 'exit-code', 'EXIT_CODE': 'exited', 'EXIT_STATUS': '1'}, 'exit 1'),
                               ({'SERVICE_RESULT': 'exit-code', 'EXIT_CODE': 'exited', 'EXIT_STATUS': '3'}, 'exit 3')):
            with self.subTest(words):
                op = self.settle(self.started({'argv': ['git', 'status', words]}), 'fatal: not a repo\n', **environ)
                self.assertEqual((op['state'], op['verdict']), ('failed', words))

    def test_a_kill_or_a_timeout_is_unknown_and_the_same_instruction_never_runs_it_again(self):
        for n, (environ, words) in enumerate((
                ({'SERVICE_RESULT': 'timeout', 'EXIT_CODE': 'killed', 'EXIT_STATUS': 'TERM'}, 'time limit'),
                ({'SERVICE_RESULT': 'signal', 'EXIT_CODE': 'killed', 'EXIT_STATUS': 'KILL'}, 'stopped (killed)'),
                ({'SERVICE_RESULT': 'success', 'EXIT_CODE': 'dumped', 'EXIT_STATUS': 'SEGV'}, 'stopped (dumped)'))):
            with self.subTest(words):
                args = {'argv': ['gh', 'issue', 'list', str(n)]}
                op_id = self.started(args)
                op = self.settle(op_id, **environ)
                self.assertEqual(op['state'], 'unknown')
                self.assertIn(words, op['verdict'])
                self.assertIn('partial', op['verdict'])
                launched = len(self.launches())
                again = self.run_owner(args)
                self.assertEqual((again['op']['id'], again['duplicate']), (op_id, True))
                self.assertEqual(again['result']['native']['service_result'], environ['SERVICE_RESULT'])
                self.assertEqual(len(self.launches()), launched)
                deliberate = self.run_owner(args, client_ref='again-' + str(n))     # unknown: inspected, never doubled
                self.assertEqual((deliberate['op']['id'], deliberate['duplicate']), (op_id, True))
                self.assertEqual(len(self.launches()), launched)

    def test_only_a_bounded_tail_of_a_flooded_log_is_kept(self):
        op_id = self.started()
        output = 'head-marker\n' + ''.join('line %06d of a long build log\n' % i for i in range(fam.TAIL_BYTES // 16)) \
            + 'tail-marker\n'
        self.settle(op_id, output, **SUCCESS)
        result = self.admin.result(op_id, 1)
        self.assertLessEqual(len(result['data']['output_tail']), fam.TAIL_CHARS)
        self.assertTrue(result['data']['output_tail'].endswith('tail-marker\n'))
        self.assertNotIn('head-marker', result['data']['output_tail'])
        self.assertEqual(result['native']['output_bytes'], len(output))

    def test_settle_refuses_an_operation_that_is_not_an_owner_level_unit(self):
        comment = self.comment()['op']['id']
        with self.assertRaises(adm.Refusal) as e:
            fam.settle(comment, 1, environ=SUCCESS, admin=self.admin)
        self.assertEqual(e.exception.code, 'settle')
        self.assertEqual(self.store.read(comment)['state'], 'running')
        op_id = self.started()
        with self.assertRaises(adm.Refusal):
            fam.settle(op_id, 2, environ=SUCCESS, admin=self.admin)      # no such step
        self.assertEqual(self.store.read(op_id)['state'], 'running')

    def test_the_log_and_the_script_go_even_when_the_settle_fails(self):
        op_id = self.started({'script': 'echo hi'})
        staged, log = fam.paths(self.admin, op_id)
        log.write_text('hi\n')
        with patch.object(self.admin, 'settle', side_effect=RuntimeError('store')), self.assertRaises(RuntimeError):
            fam.settle(op_id, 1, environ=SUCCESS, admin=self.admin)
        self.assertFalse(staged.exists() or log.exists())
        self.assertEqual(fam.main(['settle', 'not-an-op', '1']), 2)

    def test_prune_removes_raw_files_after_a_store_read_prevents_settlement(self):
        op_id = self.started({'script': 'echo fixture'})
        script, log = fam.paths(self.admin, op_id)
        log.write_text('fixture output\n')
        with patch.object(self.store, 'read', side_effect=adm.st.StoreError('unavailable')):
            with self.assertRaises(adm.st.StoreError):
                fam.settle(op_id, 1, environ=FAILURE, admin=self.admin)
        self.assertTrue(script.exists() and log.exists())
        self.reconcile_failed_owner_then_prune(op_id)
        self.assertFalse(script.exists() or log.exists())

    def test_prune_removes_raw_files_left_by_a_killed_stop_hook(self):
        op_id = self.started({'script': 'echo fixture'})
        script, log = fam.paths(self.admin, op_id)
        # A killed ExecStopPost leaves no result or finally cleanup. Model its disk state;
        # no live unit or owner command is run.
        log.write_text('fixture output before stop hook was killed\n')
        self.assertFalse((self.store.ops / (op_id + '.result.1.json')).exists())
        self.reconcile_failed_owner_then_prune(op_id)
        self.assertFalse(script.exists() or log.exists())

    def reconcile_failed_owner_then_prune(self, op_id):
        answer = ('LoadState=loaded\nInvocationID=' + INVOCATION + '\nActiveState=failed\n'
                  'Result=exit-code\nExecMainCode=1\nExecMainStatus=1\n').encode()
        self.admin.runner = lambda argv, timeout=60: (0, answer, b'')
        with patch.object(adm, '_systemd', return_value=(0, answer, b'')):
            self.admin.reconcile()
        self.assertEqual(self.store.read(op_id)['state'], 'failed')
        self.store.prune()
        self.assertEqual(self.store.read(op_id)['state'], 'failed')

    def test_readback_reads_this_invocations_result_and_never_guesses(self):
        op = self.store.read(self.started())

        def systemd(text, rc=0):
            return lambda argv, timeout=60: (rc, text.encode(), b'')
        same = 'LoadState=loaded\nInvocationID=' + INVOCATION + '\n'
        self.assertEqual(fam.readback(op, systemd(same + 'ActiveState=inactive\nResult=success\nExecMainCode=1\nExecMainStatus=0\n')),
                         'succeeded')
        self.assertEqual(fam.readback(op, systemd(same + 'ActiveState=failed\nResult=exit-code\nExecMainCode=1\n'
                                                         'ExecMainStatus=3\n')), 'failed')
        for text, rc in ((same + 'ActiveState=active\n', 0), ('LoadState=not-found\n', 0),
                         (same + 'ActiveState=failed\nResult=timeout\nExecMainCode=2\nExecMainStatus=15\n', 0),
                         ('LoadState=loaded\nInvocationID=' + 'f' * 32 + '\nActiveState=inactive\nResult=success\n'
                          'ExecMainStatus=0\n', 0), ('', 1)):
            with self.subTest(text, rc=rc):
                self.assertIsNone(fam.readback(op, systemd(text, rc)))
        self.assertIsNone(fam.readback(dict(op, steps=[dict(op['steps'][0], invocation_id=None)]),
                                       systemd(same + 'ActiveState=inactive\nResult=success\nExecMainStatus=0\n')))

    def test_reconcile_settles_a_unit_that_ended_unseen_from_its_own_result(self):
        op_id = self.started()
        answer = ['ActiveState=inactive\n', 'LoadState=loaded\nInvocationID=' + INVOCATION + '\nActiveState=inactive\n'
                                             'Result=success\nExecMainCode=1\nExecMainStatus=0\n']
        with patch.object(adm, '_systemd', side_effect=lambda argv, timeout=60: (0, answer[-1].encode(), b'')):
            self.admin.runner = lambda argv, timeout=60, stdin=b'': (0, answer[0].encode(), b'')
            self.admin.reconcile()
        op = self.store.read(op_id)
        self.assertEqual(op['state'], 'succeeded')
        self.assertIn('native readback', op['verdict'])


# ---------- secrets.reveal ----------

class RevealTests(Case):
    VALUE = 'synthetic-<value>&' + 'v' * 20

    @staticmethod
    def relay_control(sent, reply=None):
        """The relay's control socket as reveal uses it: the request and the sealed file's text it carried."""
        def control(req, fds=(), **kwargs):
            [fd] = fds
            sent.append((req, relay.sealed_bytes(fd, req['utf8_size'], 1 << 16).decode('utf-8')))
            return reply if reply is not None else {'ok': True, 'sent': True, 'message_id': 77, 'exact': True}
        return control

    @staticmethod
    def no_broker(payload):
        raise AssertionError('a catalog binding never asks the Password Manager broker')

    def reveal(self, args, reply=None, value=VALUE, exchange=None, **step):
        sent = []
        client = Mock()
        client.return_value.fetch.return_value = value
        with patch.object(s, 'protected_json', return_value=v3()), patch.object(s, 'Client', client), \
                patch.object(s, 'exchange', side_effect=exchange or self.no_broker):
            out = fam.reveal({'op': 'op-0123456789ab', 'n': 1, 'capability': 'secrets.reveal', 'args': args, **step},
                             control=self.relay_control(sent, reply))
        return out, sent

    def test_the_value_goes_to_the_owners_dm_in_a_sealed_file_and_never_into_the_result(self):
        out, sent = self.reveal({'alias': 'ops-admin', 'name': 'CLOUD_TOKEN'}, reply_to=4242)
        [(req, value)] = sent
        self.assertEqual(req, {'v': 1, 'op': 'secret.send', 'label': 'ops-admin/CLOUD_TOKEN (you asked OM Hermes for it):',
                               'utf8_size': len(self.VALUE.encode()), 'dedupe_key': 'reveal:op-0123456789ab',
                               'reply_to': 4242})
        self.assertEqual(value, self.VALUE, 'exactly the value, no escaping')
        self.assertNotIn('v' * 20, json.dumps(req), 'never in JSON text')
        self.assertNotIn('v' * 20, json.dumps(out))
        self.assertEqual(out['native'], {'sent_to': 'owner Telegram DM', 'message_id': 77, 'binding': 'ops-admin/CLOUD_TOKEN',
                                         'exact': True})

    def test_a_relay_that_did_not_confirm_is_unknown_and_one_that_refused_is_definite(self):
        for reply, definite in (({'ok': False, 'error': 'Telegram is unreachable', 'sent': None}, False), ('garbage', False),
                                ({'ok': False, 'sent': False, 'deleted': True, 'error': 'Telegram did not show the value '
                                  'exactly, so CE deleted the message'}, True)):
            with self.subTest(reply), self.assertRaises(ex.StepError) as e:
                self.reveal({'alias': 'ops-admin', 'name': 'CLOUD_TOKEN'}, reply=reply)
            self.assertEqual((e.exception.code, e.exception.definite), ('relay', definite))
            self.assertNotIn('v' * 20, str(e.exception))
        with self.assertRaises(ex.StepError) as e:
            self.reveal({'alias': 'ops-admin', 'name': 'CLOUD_TOKEN'},
                        reply={'ok': False, 'sent': False, 'error': 'too_long: the value with its label is 5000 UTF-16 units'})
        self.assertEqual((e.exception.code, e.exception.definite), ('too_long', True))

    def test_an_unknown_or_held_binding_sends_nothing(self):
        for args in ({'alias': 'ops-admin', 'name': 'HELD_TOKEN'}, {'alias': 'ops-admin', 'name': 'NOPE'},
                     {'alias': 'nope', 'name': 'X'}):
            with self.subTest(args), self.assertRaises(ex.StepError) as e:
                self.reveal(args)
            self.assertEqual(e.exception.code, 'secret')
        # A Password Manager name is the broker's to resolve (4.5.0); an unbound one sends nothing either.
        asked = []
        with self.assertRaises(ex.StepError) as e:
            self.reveal({'alias': 'password-manager', 'name': 'GITHUB_J3W1_PASSWORD'},
                        exchange=lambda payload: asked.append(json.loads(payload)) or b'{"ok":false,"code":"not_bound"}')
        self.assertEqual(e.exception.code, 'secret')
        self.assertIn('not_bound', str(e.exception))
        self.assertEqual([r['operation'] for r in asked], ['pm.get'])

    def test_dispatch_is_marked_only_just_before_the_relay_is_asked(self):
        # Until the relay is asked nothing can have reached the owner: a failure is not-dispatched (the
        # operation fails and may run again). From then on a lost answer is unknown: it may have arrived.
        seen = []
        intent = {'dispatched': False}
        token = ex.DISPATCH.set(intent)
        try:
            client = Mock()
            client.return_value.fetch.return_value = self.VALUE
            with patch.object(s, 'protected_json', return_value=v3()), patch.object(s, 'Client', client):
                fam.reveal({'op': 'op-0123456789ab', 'n': 1, 'capability': 'secrets.reveal',
                            'args': {'alias': 'ops-admin', 'name': 'CLOUD_TOKEN'}},
                           control=lambda req, fds=(): seen.append(dict(intent)) or {'ok': True, 'message_id': 79})
        finally:
            ex.DISPATCH.reset(token)
        self.assertEqual(seen, [{'dispatched': True}])

    def test_a_value_too_long_counted_in_utf16_units_or_a_vault_that_did_not_answer_sends_nothing(self):
        failing = Mock()
        failing.return_value.fetch.side_effect = s.Refusal('The vault did not answer.')
        frame = len(('ops-admin/CLOUD_TOKEN (you asked OM Hermes for it):\n\n' + relay.SECRET_TAIL).encode('utf-16-le')) // 2
        cases = {'too_long': dict(value='v' * (4097 - frame)),
                 'too_long (non-BMP)': dict(value='😀' * ((4096 - frame) // 2 + 1)),   # under 4096 characters
                 'secret': dict(client=failing),
                 'catalog': dict(catalog=OSError('catalog unreadable'))}
        for name, case in cases.items():
            with self.subTest(name):
                intent = {'dispatched': False}
                token = ex.DISPATCH.set(intent)
                sent = []
                client = case.get('client')
                if client is None:
                    client = Mock()
                    client.return_value.fetch.return_value = case.get('value', self.VALUE)
                catalog = case.get('catalog')
                try:
                    with patch.object(s, 'protected_json', **({'side_effect': catalog} if catalog else
                                                               {'return_value': v3()})), \
                            patch.object(s, 'Client', client), self.assertRaises(ex.StepError) as e:
                        fam.reveal({'op': 'op-0123456789ab', 'n': 1, 'capability': 'secrets.reveal',
                                    'args': {'alias': 'ops-admin', 'name': 'CLOUD_TOKEN'}},
                                   control=self.relay_control(sent))
                finally:
                    ex.DISPATCH.reset(token)
                self.assertEqual(e.exception.code, 'secret' if name == 'catalog' else name.split()[0])
                self.assertEqual((sent, intent['dispatched']), ([], False))
                self.assertNotIn('v' * 20, str(e.exception))
        # The largest value that fits is sent.
        out, sent = self.reveal({'alias': 'ops-admin', 'name': 'CLOUD_TOKEN'}, value='v' * (4096 - frame))
        self.assertEqual(len(sent), 1)

    def execute(self, client_ref, *, value=VALUE, control=None, catalog=None):
        """One admitted reveal through the executor's entry point and settle, as its root unit runs it."""
        args = {'alias': 'ops-admin', 'name': 'CLOUD_TOKEN'}
        reply = self.instruct('secrets.reveal', args, client_ref=client_ref)
        op_id = reply['op']['id']
        step = {'op': op_id, 'n': 1, 'capability': 'secrets.reveal', 'args': args}
        folder = self.tmp / 'govr' / (op_id[3:] + '-1')
        folder.mkdir(parents=True)
        client = Mock()
        client.return_value.fetch.return_value = value
        vault = {'side_effect': catalog} if catalog else {'return_value': v3()}
        with patch.object(ex, 'trusted_path'), patch.object(ex, 'credential', return_value=json.dumps(step).encode()), \
                patch.object(s, 'protected_json', **vault), patch.object(s, 'Client', client), \
                patch.object(relay, 'control', side_effect=control or self.relay_control([])), \
                patch.dict(os.environ, STATE_DIRECTORY=str(folder)), contextlib.redirect_stdout(io.StringIO()) as printed:
            ex.main([op_id, '1'])
        self.assertNotIn('v' * 20, printed.getvalue())
        result = json.loads((folder / 'result.json').read_text())
        dispatched = (folder / 'dispatch.json').exists()
        return self.admin.settle(op_id, 1, service_result='success', state_root=folder.parent), result, dispatched

    def test_through_the_executor_nothing_sent_fails_and_a_lost_answer_is_unknown(self):
        def lost(req, fds=()):
            raise OSError('relay socket closed')
        for ref, case, outcome, state, dispatched in (
                ('reveal-long', dict(value='v' * 4096), 'not-dispatched', 'failed', False),
                ('reveal-vault', dict(catalog=OSError('catalog unreadable')), 'not-dispatched', 'failed', False),
                ('reveal-lost', dict(control=lost), 'unknown', 'unknown', True),
                ('reveal-inexact', dict(control=lambda req, fds=(): {'ok': False, 'sent': False, 'deleted': True,
                                                                    'error': 'not exact'}), 'failed', 'failed', True)):
            with self.subTest(ref):
                op, result, marked = self.execute(ref, **case)
                self.assertEqual((result['outcome'], op['state'], marked), (outcome, state, dispatched))
                self.assertNotIn('v' * 20, json.dumps(op) + json.dumps(result))
        # Family X is never marked before its own seam: the executor does not pre-dispatch it.
        self.assertEqual(self.execute('reveal-ok')[0]['state'], 'succeeded')

    def test_through_admission_the_record_and_the_reply_never_hold_the_value(self):
        reply = self.instruct('secrets.reveal', {'alias': 'ops-admin', 'name': 'CLOUD_TOKEN'})
        op_id = reply['op']['id']
        [launch] = self.launches()
        self.assertIn('--unit=' + adm.GOVR + op_id[3:] + '-1', launch)       # a root step, not Hermes's process
        step = {'op': op_id, 'n': 1, 'capability': 'secrets.reveal', 'args': {'alias': 'ops-admin', 'name': 'CLOUD_TOKEN'}}
        folder = self.tmp / 'govr' / (op_id[3:] + '-1')
        folder.mkdir(parents=True)
        client = Mock()
        client.return_value.fetch.return_value = self.VALUE
        sent = []
        with patch.object(ex, 'trusted_path'), patch.object(ex, 'credential', return_value=json.dumps(step).encode()), \
                patch.object(s, 'protected_json', return_value=v3()), patch.object(s, 'Client', client), \
                patch.object(relay, 'control', side_effect=self.relay_control(sent, {'ok': True, 'message_id': 78,
                                                                                    'exact': True})), \
                patch.dict(os.environ, STATE_DIRECTORY=str(folder)), contextlib.redirect_stdout(io.StringIO()) as printed:
            self.assertEqual(ex.main([op_id, '1']), 0)
        self.assertNotIn('v' * 20, printed.getvalue())
        self.assertEqual(sent[0][1], self.VALUE)
        op = self.admin.settle(op_id, 1, service_result='success', state_root=folder.parent)
        self.assertEqual(op['state'], 'succeeded')
        for text in (json.dumps(op), json.dumps(self.admin.result(op_id, 1)), json.dumps(reply)):
            self.assertNotIn('v' * 20, text)
        self.assertEqual(self.admin.result(op_id, 1)['native']['message_id'], 78)

    def test_a_reveal_needs_the_owners_instruction_and_a_name_for_the_action(self):
        req = {'v': 3, 'capability': 'secrets.reveal', 'args': {'alias': 'ops-admin', 'name': 'CLOUD_TOKEN'}}
        with self.assertRaises(adm.Refusal) as e:
            self.admin.request(dict(req, source={'kind': 'telegram'}, client_ref=''), self.integration())
        self.assertEqual(e.exception.code, 'client_ref')
        with self.assertRaises(adm.Refusal) as e:
            self.admin.request(dict(req, client_ref='reveal-cloud-token'), self.integration())
        self.assertEqual(e.exception.code, 'source')
        with self.assertRaises(adm.Refusal) as e:
            self.admin.request(dict(req, source={'kind': 'telegram'}, client_ref='concierge-reveal'), self.hermes())
        self.assertEqual(e.exception.code, 'concierge_only')
        self.assertEqual(self.store.list(), [])


# ---------- the table ----------

class TableTests(unittest.TestCase):
    def test_the_owner_family_launches_its_units_itself_and_reveals_in_a_root_step(self):
        for cid in ('owner.exec',):
            with self.subTest(cid):
                self.assertIs(families.launcher(cid), fam.launch)
                self.assertIs(families.readback(cid), fam.readback)
                self.assertNotIn(cid, families.steps())
                self.assertEqual(families.network_allow(cid), ())
                self.assertEqual(caps.get(cid).profile, 'owner')
        self.assertIs(families.planner('owner.exec'), fam.plan_exec)
        self.assertIs(fam.READBACK['owner.exec'], fam.readback, 'owner.exec keeps its exit readback')
        self.assertEqual(families.steps()['secrets.reveal'], (fam.reveal, None))
        self.assertEqual(caps.get('secrets.reveal').profile, 'root')
        for cid in ('owner.exec', 'secrets.reveal'):
            cap = caps.get(cid)
            self.assertNotIn('monitor', cap.peers, cid)
            self.assertNotEqual(cap.cls, 'O', cid)            # every one needs the owner's instruction
        self.assertEqual(caps.get('owner.exec').cancel, 'native')


class ReadInputTests(unittest.TestCase):
    """The owner's protected input: a refusal carries no trace of the bytes (#137 review, PM-7 class)."""

    def test_bytes_that_are_not_utf8_leave_nothing_in_the_exception_chain(self):
        import om_delivery
        from om_admin_exec import StepError
        secret = b'SENTINEL-OWNER-INPUT-\xff\xfe'
        fd = om_delivery.sealed(secret)
        try:
            with self.assertRaises(StepError) as caught:
                fam.read_input(fd)
        finally:
            os.close(fd)
        e = caught.exception
        self.assertIsNone(e.__context__)
        self.assertIsNone(e.__cause__)
        self.assertNotIn('SENTINEL', repr(e) + str(e))

    def test_valid_input_is_returned_exactly(self):
        import om_delivery
        fd = om_delivery.sealed('  Ünïcode ${x}  '.encode('utf-8'))
        try:
            self.assertEqual(fam.read_input(fd), '  Ünïcode ${x}  ')
        finally:
            os.close(fd)


if __name__ == '__main__':
    unittest.main()
