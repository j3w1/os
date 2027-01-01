"""The ce-edge family of the CE administrator (family E), mocked.

A fake SSH process records the arguments, environment, files and JSON input and supplies replies.
The policy, the registry and the store are temporary files. No gateway is reached."""
import base64
import contextlib
import hashlib
import io
import json
import os
import pathlib
import selectors
import stat
import struct
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, patch

import support  # noqa: F401
import om_admin as adm
import om_admin_capabilities as caps
import om_admin_credential as cred
import om_admin_exec as ex
import om_admin_families as families
import om_admin_fam_edge as edge
import om_core as c
from celive import requires_live
from test_admin import REGISTERED, AdminCase, ed25519_key


def _s(b):
    return struct.pack('>I', len(b)) + b


HOST_KEY = 'ssh-ed25519 ' + base64.b64encode(_s(b'ssh-ed25519') + _s(b'H' * 32)).decode()
OTHER_HOST_KEY = 'ssh-ed25519 ' + base64.b64encode(_s(b'ssh-ed25519') + _s(b'O' * 32)).decode()
EDGE = {'address': '198.51.100.48', 'host_key': HOST_KEY, 'user': 'gateway_client'}
KEY, KEY_FP = ed25519_key()
KEY_BODY = KEY.decode().splitlines()[1]
LIST = 'route.list'
CLOSE = 'route.preview.close'
HEALTH = 'edge.health'
HEALTH_OK = dict(version='1.2.3', nginx_config_valid=True, nginx_running=True,
                 renewal=dict(last_success=1, active=True), expiry=dict(last_success=1, active=True),
                 certificates=[], wildcard_expires_at=4102444800, kernel_restart_pending=False, firewall_loaded=True)
SMOKE = 'smoke.dev.example.com'
OTHER = 'other.dev.example.com'
ROUTE = dict(id=SMOKE, hostname=SMOKE, owner='team', kind='preview', target='192.0.2.2:20001',
             visibility='public', health_path='/', expires_at=2000000000, certificate='dev.example.com',
             dns={'mode': 'external'})
CLOSE_PLAN = dict(operation=CLOSE, before=ROUTE, after=None, undo='route.undo')
CLOSED = dict(changed=SMOKE, tested=['nginx', 'gateway'], undo='route.undo', after=None)
OWNER = {'login': 'j3w1', 'github_id': 1000001}
MONITOR = {'kind': 'monitor', 'peer': 'monitor', 'unit': adm.MONITOR_UNIT}
#: What the relay answers for ingress.get: the owner's latest Telegram message (no text, its digest).
MESSAGE = {'update_id': 900, 'message_id': 77, 'date': 1790000000, 'text_sha256': 'a' * 64, 'reply_to': None}


def listing(*routes):
    return {'routes': routes, 'last_verified': {row['id']: None for row in routes}}


def removal_answers(before=True, after=False):
    return {LIST: [listing(ROUTE) if before else listing(), listing(ROUTE) if after else listing()],
            CLOSE: [CLOSE_PLAN, CLOSED]}


def ctx(edge_=EDGE):
    return {'policy': {'edge': edge_}}


def plan(cap_id, args=None):
    return edge.PLANNERS[cap_id](args or {}, ctx())


def step(cap_id, args=None):
    return {'op': 'op-0123456789ab', 'n': 1, 'capability': cap_id, 'args': args or {},
            'facts': plan(cap_id, args), 'plan_digest': 'sha256:x', 'owner': 'j3w1'}


class FakeSsh:
    """Records each ssh call with the files its command line names, as they are while it runs."""

    def __init__(self, answers):
        self.answers = {k: (list(v) if isinstance(v, list) else v) for k, v in answers.items()}
        self.calls = []

    @contextlib.contextmanager
    def __call__(self, argv, *, env, stdin, stdout, stderr):
        request = json.load(stdin)
        if (stdout, stderr) != (subprocess.PIPE, subprocess.DEVNULL):
            raise AssertionError('unexpected SSH output channels')
        if (set(request) != {'op', 'api_version', 'params', 'check'} or request['api_version'] != 'ce-edge/v1'
                or not isinstance(request['params'], dict) or type(request['check']) is not bool):
            raise AssertionError('invalid gateway request')
        key_path = argv[argv.index('-i') + 1]
        hosts_path = next(a.split('=', 1)[1] for a in argv if a.startswith('UserKnownHostsFile='))
        self.calls.append({'argv': list(argv), 'env': dict(env), 'request': request,
                           'key': pathlib.Path(key_path).read_bytes(), 'key_path': key_path,
                           'key_mode': stat.S_IMODE(os.stat(key_path).st_mode),
                           'known_hosts': pathlib.Path(hosts_path).read_bytes(),
                           'hosts_mode': stat.S_IMODE(os.stat(hosts_path).st_mode),
                           'folder_mode': stat.S_IMODE(os.stat(os.path.dirname(key_path)).st_mode)})
        answer = self.answers[request['op']]
        if isinstance(answer, list):
            answer = answer.pop(0)
        with tempfile.TemporaryFile() as stream:
            if isinstance(answer, BaseException):
                proc = Mock(stdout=stream)
                proc.poll.return_value = None
                proc.wait.side_effect = answer
                self.calls[-1]['proc'] = proc
                yield proc
                return
            rc, data = answer if isinstance(answer, tuple) else (
                0, json.dumps({'api_version': 'ce-edge/v1', 'ok': True, 'result': answer}).encode())
            stream.write(data)
            stream.seek(0)
            proc = Mock(stdout=stream)
            proc.poll.return_value = rc
            proc.wait.return_value = rc
            self.calls[-1]['proc'] = proc
            yield proc

    def requests(self):
        return [(r['op'], r['params'], r['check']) for r in (call['request'] for call in self.calls)]

    @contextlib.contextmanager
    def installed(self, tmp):
        # PollSelector can read a temporary regular file, unlike Linux epoll.
        with (patch.object(subprocess, 'Popen', self), patch.object(edge, 'TMP', str(tmp)),
              patch.object(selectors, 'DefaultSelector', selectors.PollSelector)):
            yield


class EdgeCase(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.tmp = pathlib.Path(t.name)

    def run_step(self, step_, answers, key=KEY):
        fake = FakeSsh(answers)
        with fake.installed(self.tmp):
            try:
                return ex.run_step(step_, lambda name: key if name == 'gateway-key' else self.fail(name)), fake
            finally:
                self.assertEqual(list(self.tmp.iterdir()), [], 'the key and known-hosts files outlived the step')

    def refused(self, step_, answers, code, key=KEY):
        fake = FakeSsh(answers)
        with fake.installed(self.tmp):
            with self.assertRaises(ex.StepError) as e:
                ex.run_step(step_, lambda name: key if name == 'gateway-key' else self.fail(name))
        self.assertEqual(e.exception.code, code, str(e.exception))
        self.assertEqual(list(self.tmp.iterdir()), [])
        self.assertNotIn(KEY_BODY, str(e.exception))
        return fake


# ---------- ssh: the command line, the environment, the files ----------

class SshTests(EdgeCase):
    def test_the_exact_ssh_command_line_and_environment(self):
        out, fake = self.run_step(step(HEALTH), {HEALTH: HEALTH_OK, LIST: listing()})
        self.assertEqual(fake.requests(), [(HEALTH, {}, False), (LIST, {}, False)])
        for call in fake.calls:
            folder = os.path.dirname(call['key_path'])
            self.assertEqual(os.path.dirname(folder), str(self.tmp))
            self.assertTrue(os.path.basename(folder).startswith('ce-edge-'))
            self.assertEqual(call['argv'], [
                '/usr/bin/ssh', '-F', '/dev/null', '-T', '-a', '-x',
                '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', '-o', 'ServerAliveInterval=5',
                '-o', 'ServerAliveCountMax=2', '-o', 'StrictHostKeyChecking=yes', '-o', 'GlobalKnownHostsFile=/dev/null',
                '-o', 'HostKeyAlias=ce-edge', '-o', 'HostKeyAlgorithms=ssh-ed25519', '-o', 'UpdateHostKeys=no',
                '-o', 'CheckHostIP=no', '-o', 'VerifyHostKeyDNS=no', '-o', 'IdentitiesOnly=yes', '-o', 'IdentityAgent=none',
                '-o', 'AddKeysToAgent=no', '-o', 'PKCS11Provider=none', '-o', 'PreferredAuthentications=publickey',
                '-o', 'PasswordAuthentication=no', '-o', 'KbdInteractiveAuthentication=no', '-o', 'GSSAPIAuthentication=no',
                '-o', 'HostbasedAuthentication=no', '-o', 'EnableSSHKeysign=no', '-o', 'ForwardAgent=no',
                '-o', 'ForwardX11=no', '-o', 'ClearAllForwardings=yes', '-o', 'Tunnel=no', '-o', 'PermitLocalCommand=no',
                '-o', 'ControlMaster=no', '-o', 'ControlPath=none', '-o', 'ProxyCommand=none', '-o', 'ProxyJump=none',
                '-o', 'CanonicalizeHostname=no', '-o', 'RequestTTY=no', '-o', 'EscapeChar=none', '-o', 'LogLevel=ERROR',
                '-o', 'Port=22', '-o', 'UserKnownHostsFile=' + folder + '/known_hosts',
                '-i', folder + '/key', '-l', 'gateway_client', '--', '198.51.100.48'])
            self.assertEqual(call['env'], {'PATH': '/usr/bin', 'LANG': 'C.UTF-8'})
            timeout = call['proc'].wait.call_args.kwargs['timeout']
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, 90)
            self.assertEqual(call['folder_mode'], 0o700)
        self.assertEqual(out['native']['version'], '1.2.3')

    def test_no_key_material_reaches_argv_the_environment_or_the_result(self):
        out, fake = self.run_step(step('edge.preview.remove', {'id': SMOKE}), removal_answers())
        self.assertEqual(len(fake.calls), 4)
        for call in fake.calls:
            self.assertEqual((call['key'], call['key_mode']), (KEY, 0o600))      # the key is only a 0600 file
            visible = json.dumps([call['argv'], call['env'], call['request']])
            for secret in (KEY_BODY, 'PRIVATE KEY', KEY_FP):
                self.assertNotIn(secret, visible)
            self.assertNotIn('SSH_AUTH_SOCK', call['env'])
            self.assertNotIn('-A', call['argv'])
        self.assertNotIn(KEY_BODY, json.dumps(out))

    def test_the_known_hosts_file_holds_exactly_the_pinned_key(self):
        _, fake = self.run_step(step('edge.preview.list'), {LIST: listing()})
        for call in fake.calls:
            self.assertEqual(call['known_hosts'], ('ce-edge ' + HOST_KEY + '\n').encode())
            self.assertEqual(call['hosts_mode'], 0o600)
            for pinned in ('StrictHostKeyChecking=yes', 'GlobalKnownHostsFile=/dev/null', 'HostKeyAlias=ce-edge'):
                self.assertIn(pinned, call['argv'])

    def test_a_credential_that_is_not_a_key_is_refused_before_any_connection(self):
        fake = self.refused(step('edge.health'), {}, 'credential', key=b'gho_' + b'T' * 36)
        self.assertEqual(fake.calls, [])

    def test_ssh_failures_are_named_and_leave_nothing_behind(self):
        for error in (OSError('host key rejected'), OSError('permission denied'), OSError('unreachable'),
                      TimeoutError('connection timed out'), ConnectionResetError(), (255, b'')):
            with self.subTest(error=error):
                fake = self.refused(step(HEALTH), {HEALTH: error}, 'gateway')
                self.assertEqual(len(fake.calls), 1)

    def test_the_process_runs_with_json_stdin_a_bounded_wait_and_only_the_given_environment(self):
        with patch.object(subprocess, 'Popen') as popen, tempfile.TemporaryFile() as stream:
            proc = popen.return_value.__enter__.return_value
            proc.stdout = stream
            proc.poll.return_value = None
            proc.wait.side_effect = subprocess.TimeoutExpired(['ssh'], 40)
            with (patch.object(selectors, 'DefaultSelector', selectors.PollSelector),
                  self.assertRaisesRegex(ValueError, 'outcome unknown')):
                c.edge_call(HEALTH, {}, argv=['/usr/bin/ssh'], env={'PATH': '/usr/bin'}, timeout=40)
            self.assertEqual(popen.call_args.args, (['/usr/bin/ssh'],))
            self.assertEqual(popen.call_args.kwargs['env'], {'PATH': '/usr/bin'})
            self.assertLessEqual(proc.wait.call_args.kwargs['timeout'], 40)
            proc.kill.assert_called_once_with()

    def test_an_oversized_answer_is_refused(self):
        data = json.dumps(dict(api_version='ce-edge/v1', ok=True, result=listing())).encode()
        self.refused(step('edge.preview.list'), {LIST: (0, data.ljust(c.EDGE_LIMIT + 1))}, 'gateway')


@requires_live
class InstalledOpenSshTests(EdgeCase):
    """The installed ssh accepts every option CE passes (ssh -G evaluates them and exits; nothing connects)."""

    def test_ssh_dash_g_accepts_the_option_set(self):
        target = edge.check_target(dict(EDGE, address='192.0.2.1'))
        with patch.object(edge, 'TMP', str(self.tmp)), edge.Session(target, KEY) as session:
            argv = session.argv()
            p = subprocess.run([argv[0], '-G', *argv[1:]], capture_output=True, timeout=20)
            config = p.stdout.decode()
        self.assertEqual(p.returncode, 0, p.stderr.decode()[-300:])
        for line in ('stricthostkeychecking true', 'identitiesonly yes', 'identityagent none', 'batchmode yes',
                     'globalknownhostsfile /dev/null', 'hostkeyalias ce-edge', 'forwardagent no', 'user gateway_client'):
            self.assertIn(line, config.splitlines())
        identities = [line for line in config.splitlines() if line.startswith('identityfile ')]
        self.assertEqual(len(identities), 1)


# ---------- planners ----------

class PlannerTests(unittest.TestCase):
    def test_without_an_edge_in_the_policy_every_row_refuses_by_name(self):
        for cap_id in edge.ROWS:
            with self.subTest(cap_id), self.assertRaises(families.PlanError) as e:
                edge.PLANNERS[cap_id]({}, ctx(edge_=None))
            self.assertEqual(e.exception.code, 'edge_not_configured')

    def test_a_host_key_or_target_of_the_wrong_shape_is_refused(self):
        for host_key in ('ssh-rsa ' + HOST_KEY.split()[1], 'ssh-ed25519 ' + 'A' * 68, HOST_KEY + ' root@ce-edge',
                         'ssh-ed25519 ' + base64.b64encode(_s(b'ssh-ed25519') + _s(b'H' * 31) + b'X').decode(),
                         'ecdsa-sha2-nistp256 AAAA', None, ''):
            with self.subTest(host_key), self.assertRaises(families.PlanError) as e:
                edge.PLANNERS['edge.health']({}, ctx(edge_=dict(EDGE, host_key=host_key)))
            self.assertEqual(e.exception.code, 'edge_host_key')
        for bad in (dict(EDGE, address='ce-edge'), dict(EDGE, user='root;id'), dict(EDGE, port=22), ['198.51.100.48']):
            with self.subTest(bad), self.assertRaises(families.PlanError) as e:
                edge.PLANNERS['edge.health']({}, ctx(edge_=bad))
            self.assertEqual(e.exception.code, 'edge_policy')

    def test_the_policy_and_the_planner_agree_on_a_good_edge(self):
        policy = adm.validate_policy({'edge': EDGE}, set())
        self.assertEqual(edge.PLANNERS['edge.health']({}, {'policy': policy}),
                         {'edge': EDGE, 'api_version': 'ce-edge/v1', 'capability': 'edge.health', 'hostname': None})

    def test_removal_binds_the_exact_target_and_hostname(self):
        args = {'id': SMOKE}
        removal = edge.PLANNERS['edge.preview.remove']
        first = removal(args, ctx())
        self.assertEqual(first, removal(args, ctx()))
        self.assertNotEqual(first, removal({'id': OTHER}, ctx()))
        for change in (dict(host_key=OTHER_HOST_KEY), dict(address='192.0.2.20'), dict(user='other')):
            self.assertNotEqual(first, removal(args, ctx(dict(EDGE, **change))))

    def test_a_preview_id_outside_the_regex_is_refused_by_the_planner_and_the_step(self):
        for bad in ('a b', 'x;reboot', '../etc', '-rf', 'UPPER', 'a' * 41, 'x$(id)', '', 7,
                    'dev.example.com', 'x.y.dev.example.com', 'smoke.example.com', 'smoke.dev.example.com.'):
            with self.subTest(bad), self.assertRaises(families.PlanError) as e:
                edge.PLANNERS['edge.preview.remove']({'id': bad}, ctx())
            self.assertEqual(e.exception.code, 'format')
            forged = step('edge.preview.remove', {'id': SMOKE})
            forged['args'] = {'id': bad}
            with patch.object(edge, 'Session') as session, self.assertRaises(ex.StepError) as e:
                edge.edge_step(forged, KEY)
            self.assertEqual(e.exception.code, 'plan')
            session.assert_not_called()

    def test_every_row_has_its_step_planner_network_and_credential(self):
        rows = {cap.id for cap in caps.CAPABILITIES if cap.family == 'E' and cap.status != 'deferred'}
        self.assertEqual(rows, {HEALTH, 'edge.preview.list', 'edge.preview.remove',
                                'edge.release.install', 'edge.release.undo'})
        self.assertEqual(set(edge.ROWS), rows)
        for cap_id in edge.RESTRICTED_ROWS:
            cap = caps.get(cap_id)
            self.assertEqual((cap.profile, cap.audience), ('govx', ('gateway-key',)))
            self.assertEqual(families.steps()[cap_id], (edge.edge_step, 'gateway-key'))
            self.assertIs(families.planner(cap_id), edge.PLANNERS[cap_id])
            self.assertIsNone(families.launcher(cap_id))
            self.assertIs(edge.NETWORK[cap_id], edge.allowed_address)
        for cap_id, fn, expected_launcher in (
            ('edge.release.install', edge.edge_release_step, edge.launch_edge_release),
            ('edge.release.undo', edge.edge_release_undo_step, None),
        ):
            cap = caps.get(cap_id)
            self.assertEqual((cap.profile, cap.audience), ('govx', ('gateway-owner-key', 'gateway-key')))
            self.assertEqual(families.steps()[cap_id], (fn, 'gateway-owner-key'))
            self.assertIs(families.planner(cap_id), edge.PLANNERS[cap_id])
            self.assertIs(families.launcher(cap_id), expected_launcher)
            self.assertIs(edge.NETWORK[cap_id], edge.allowed_address)

    def test_an_unsettled_removal_stays_unknown_until_the_edge_is_read(self):
        readback = families.readback('edge.preview.remove')
        self.assertIs(readback, edge.unknown_until_observed)
        self.assertIsNone(readback({'id': 'op-0123456789ab', 'capability': 'edge.preview.remove',
                                    'steps': [{'n': 1, 'state': 'unknown'}]}))
        for cap_id in (HEALTH, 'edge.preview.list'):
            self.assertIsNone(families.readback(cap_id), cap_id + ' only reads: nothing to settle')


# ---------- the network a unit may reach ----------

class NetworkTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.policy = pathlib.Path(t.name) / 'admin.json'
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(adm, 'POLICY', self.policy))
        stack.enter_context(patch.object(c, 'config', return_value={'repos': REGISTERED}))

    def test_the_network_is_exactly_the_policy_edge_address(self):
        self.policy.write_text(json.dumps({'edge': EDGE}))
        for cap_id in edge.ROWS:
            self.assertEqual(families.network_allow(cap_id), ('198.51.100.48',))
        props = adm.govx_props('op-0123456789ab', 1, caps.get('edge.health'))
        self.assertIn('IPAddressAllow=127.0.0.53 198.51.100.48', props)
        deny = next(p for p in props if p.startswith('IPAddressDeny='))
        for local in ('100.64.0.0/10', '192.168.0.0/16', '10.0.0.0/8'):
            self.assertIn(local, deny)
        self.assertIn('LoadCredential=gateway-key:/run/om-admin/credential.sock', props)
        self.assertEqual(families.network_allow('github.identity'), ())
        self.policy.write_text(json.dumps({'edge': dict(EDGE, address='FD7A:115C:A1E0::1')}))
        self.assertEqual(families.network_allow('edge.health'), ('fd7a:115c:a1e0::1',))

    def test_no_edge_or_an_unreadable_policy_allows_no_address(self):
        self.assertEqual(families.network_allow('edge.health'), ())           # no policy file
        for text in (json.dumps({'edge': None}), '{not json', json.dumps({'edge': EDGE, 'surprise': 1}),
                     json.dumps({'edge': dict(EDGE, host_key='ssh-ed25519 ' + 'A' * 68)})):
            with self.subTest(text):
                self.policy.write_text(text)
                self.assertEqual(families.network_allow('edge.preview.remove'), ())


# ---------- the steps ----------

class StepTests(EdgeCase):
    def test_a_mismatched_api_or_unreadable_reply_stops_the_step(self):
        for reply in (b'', b'not json', b'{"api_version":"ce-edge/v2","ok":true,"result":{}}',
                      b'{"api_version":"ce-edge/v1","ok":false,"error":"denied"}',
                      b'{"api_version":"ce-edge/v1","ok":false,"ok":true,"result":{}}'):
            with self.subTest(reply=reply):
                fake = self.refused(step('edge.preview.remove', {'id': SMOKE}), {LIST: (0, reply)}, 'gateway')
                self.assertEqual(fake.requests(), [(LIST, {}, False)])

    def test_a_plan_whose_facts_disagree_with_the_executor_sends_nothing(self):
        tampered = []
        s = step('edge.health')
        s['facts']['extra'] = 'id'
        tampered.append((s, 'plan'))
        s = step('edge.preview.list')
        s['facts']['capability'] = HEALTH
        tampered.append((s, 'plan'))
        s = step(HEALTH)
        s['facts']['api_version'] = 'ce-edge/v2'
        tampered.append((s, 'plan'))
        s = step(HEALTH)
        s['facts']['edge'] = dict(EDGE, host_key='ssh-ed25519 ' + 'A' * 68)
        tampered.append((s, 'plan'))
        s = step('edge.preview.remove', {'id': SMOKE})
        s['args'] = {'id': 'x y'}
        tampered.append((s, 'plan'))
        s = step('edge.preview.remove', {'id': SMOKE})
        s['args'] = {'id': OTHER}
        tampered.append((s, 'plan'))
        s = step('edge.health')
        s['facts'] = None
        tampered.append((s, 'plan'))
        for s, code in tampered:
            with self.subTest(code=code, capability=s['capability']):
                self.assertEqual(self.refused(s, {}, code).calls, [])

    def test_health_reports_every_check_and_refuses_anything_else(self):
        checks = dict.fromkeys(('reachable', 'nginx', 'nginx-active', 'tls-renewal', 'expiry',
                                'firewall', 'wildcard-valid-14-days', 'kernel'), 0)
        for changes, expected in (({}, {}), ({'nginx_running': False}, {'nginx-active': 1}),
                                  ({'kernel_restart_pending': True}, {'kernel': 1}),
                                  ({'expiry': None, 'firewall_loaded': None}, {'expiry': None, 'firewall': None})):
            with self.subTest(changes=changes):
                out, _ = self.run_step(step(HEALTH), {HEALTH: {**HEALTH_OK, **changes}, LIST: listing()})
                self.assertEqual(out['native'], {'version': '1.2.3', 'checks': checks | expected})
                self.assertEqual(out['data']['checks'], checks | expected)
        for bad in ({}, dict(HEALTH_OK, version='3.0'), dict(HEALTH_OK, nginx_running=1),
                    dict(HEALTH_OK, expiry={}), dict(HEALTH_OK, certificates=[{}])):
            with self.subTest(bad=bad):
                self.refused(step(HEALTH), {HEALTH: bad}, 'gateway')

    def test_the_preview_list_keeps_route_fields_and_rejects_the_unexpected(self):
        second = dict(ROUTE, id=OTHER, hostname=OTHER, target='192.0.2.2:20002')
        site = dict(ROUTE, id='site.example.com', hostname='site.example.com', kind='site',
                    certificate='site.example.com', expires_at=None, target='192.0.2.2:8080')
        out, _ = self.run_step(step('edge.preview.list'), {LIST: listing(ROUTE, site, second)})
        self.assertEqual(out['native'], {'ids': [SMOKE, OTHER]})
        self.assertEqual(out['data']['routes'], [{k: v for k, v in row.items() if k != 'dns'}
                                                 for row in (ROUTE, second)])
        for bad in (listing(dict(ROUTE, id='../x')), listing(ROUTE, ROUTE), dict(listing(ROUTE), last_verified={})):
            self.refused(step('edge.preview.list'), {LIST: bad}, 'gateway')

    def test_a_removal_reads_back_nginx_and_the_route(self):
        out, fake = self.run_step(step('edge.preview.remove', {'id': SMOKE}), removal_answers())
        params = {'hostname': SMOKE}
        self.assertEqual(fake.requests(), [(LIST, {}, False), (CLOSE, params, True),
                                           (CLOSE, params, False), (LIST, {}, False)])
        self.assertEqual(out['native'], {'id': SMOKE, 'present_before': True, 'registered_after': False})
        self.assertEqual(out['verdict'], 'Preview removed.')
        out, fake = self.run_step(step('edge.preview.remove', {'id': SMOKE}), removal_answers(before=False))
        self.assertEqual(fake.requests(), [(LIST, {}, False)])
        self.assertEqual(out['verdict'], 'Preview already absent.')

    def test_a_removal_that_does_not_read_back_fails_by_name(self):
        for changes in (dict(operation='route.remove'), dict(before=dict(ROUTE, owner='other')),
                        dict(undo=None), dict(after=ROUTE)):
            answers = {**removal_answers(), CLOSE: [dict(CLOSE_PLAN, **changes)]}
            fake = self.refused(step('edge.preview.remove', {'id': SMOKE}), answers, 'gateway')
            self.assertEqual(fake.requests(), [(LIST, {}, False), (CLOSE, {'hostname': SMOKE}, True)])
        for answer in (dict(CLOSED, tested=['nginx']), dict(CLOSED, changed=OTHER), dict(CLOSED, undo=None)):
            answers = {**removal_answers(), CLOSE: [CLOSE_PLAN, answer]}
            self.refused(step('edge.preview.remove', {'id': SMOKE}), answers, 'gateway')
        self.refused(step('edge.preview.remove', {'id': SMOKE}), removal_answers(after=True), 'gateway')

    def test_health_parses_optional_route_status_and_fails_soft_on_incompatible_routes(self):
        for route, expected in ((ROUTE, True), (dict(ROUTE, owner='other'), False)):
            answers = {HEALTH: [HEALTH_OK, dict(tested=True, route=route)], LIST: listing(ROUTE)}
            out, fake = self.run_step(step(HEALTH), answers)
            self.assertEqual(fake.requests(), [(HEALTH, {}, False), (LIST, {}, False),
                                               (HEALTH, {'hostname': SMOKE}, False)])
            routes = out['data']['preview_routes']
            self.assertTrue(routes['available'])
            self.assertEqual(routes['routes'], [dict(c.edge_route(ROUTE), tested=expected)])
        for bad in ((255, b''), (0, b'{'), {}):
            out, _ = self.run_step(step(HEALTH), {HEALTH: HEALTH_OK, LIST: bad})
            self.assertEqual(out['native']['checks']['nginx'], 0)
            self.assertEqual(out['data']['preview_routes'], {'available': False, 'reason': 'unavailable'})


class AdmissionFlowTests(AdminCase):
    '''Exercise admission, step delivery and settlement with a fake SSH process.'''

    def setUp(self):
        super().setUp()
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(c, 'config', return_value={'repos': REGISTERED}))
        self.store.update_state(lambda s: s.update(setup={'at': '2026-10-05T00:00:00+00:00', 'by': 'owner',
                                                          'journal': 'j-test', 'release': '4.0.0'}, mode='normal'))
        self.use_policy({'edge': EDGE})

    def use_policy(self, policy):
        """The accepted policy (the owner always named: setup), and a fresh core reading it."""
        adm.POLICY.write_text(json.dumps({'owner': OWNER, **policy}))
        inner = self.relay

        def relay(req):
            reply = inner(req)
            return {'ok': True, 'message': dict(MESSAGE)} if req.get('op') == 'ingress.get' else reply
        self.admin = adm.Admin(self.store, registered=REGISTERED, relay=relay, runner=self.runner, now_ns=self.clock)
        self.admin.ctx['store'] = self.store

    def ask(self, cap_id, args=None, who=None):
        """Installed-root family fixture; changes retain their owner source and action name.
        Observations need neither."""
        who = self.integration() if who is None else who
        source = {'source': {'kind': 'telegram'}} if caps.get(cap_id).cls != 'O' and who is not MONITOR else {}
        req = {'v': 3, 'capability': cap_id, 'args': args or {}, **source}
        return self.admin.request(support.named(req) if source else req, who)

    def execute(self, op_id, answers):
        """What the unit would do: receive its step from the credential service, run, settle."""
        op = self.store.read(op_id)
        unit, n = op['steps'][-1]['unit'], op['steps'][-1]['n']
        instructions = json.loads(cred.deliver(unit, 'step', self.store))
        fake = FakeSsh(answers)
        intent = {'dispatched': False}
        dispatch_token = ex.DISPATCH.set(intent)
        with tempfile.TemporaryDirectory() as tmp, fake.installed(tmp):
            try:
                result = {'ok': True, **ex.run_step(instructions, lambda name: KEY if name == 'gateway-key' else self.fail(name))}
            except ex.StepError as e:
                result = {'ok': False, 'outcome': 'failed' if e.definite else
                          'unknown' if intent['dispatched'] else 'not-dispatched',
                          'code': e.code, 'verdict': str(e)}
            finally:
                ex.DISPATCH.reset(dispatch_token)
        root = self.tmp / 'private'
        (root / (op_id[3:] + '-' + str(n))).mkdir(parents=True)
        (root / (op_id[3:] + '-' + str(n)) / 'result.json').write_text(json.dumps(result))
        return self.admin.settle(op_id, n, service_result='success', state_root=root), fake

    def test_health_runs_in_the_pinned_unit_and_binds_the_gateway_api(self):
        op_id = self.ask(HEALTH, who=MONITOR)['op']['id']
        launch = next(a for a in self.runner.argvs if a[0] == 'systemd-run')
        self.assertIn('--property=IPAddressAllow=127.0.0.53 198.51.100.48', launch)
        self.assertIn('--property=LoadCredential=gateway-key:/run/om-admin/credential.sock', launch)
        facts = self.store.read(op_id)['plan']['facts']
        self.assertEqual(facts, dict(edge=EDGE, api_version='ce-edge/v1', capability=HEALTH, hostname=None))
        done, fake = self.execute(op_id, {HEALTH: HEALTH_OK, LIST: listing()})
        self.assertEqual(done['state'], 'succeeded')
        self.assertEqual(done['steps'][-1]['native']['version'], '1.2.3')
        self.assertEqual(fake.requests(), [(HEALTH, {}, False), (LIST, {}, False)])
        self.assertNotIn(KEY_BODY, json.dumps(self.admin.result(op_id, 1)))

    def test_a_removal_starts_at_once_and_requires_the_bound_target(self):
        reply = self.ask('edge.preview.remove', {'id': SMOKE})
        op = self.store.read(reply['op']['id'])
        self.assertEqual((op['state'], op['class'], reply['run']), ('running', 'M', 'detached'))
        self.assertIn('--no-block', [a for a in self.runner.argvs if a[0] == 'systemd-run'][-1])
        self.assertEqual(op['plan']['facts'], plan('edge.preview.remove', {'id': SMOKE}))
        self.assertEqual(op['plan']['locks'], ['edge:nginx'])
        cap = caps.get('edge.preview.remove')
        self.admin.effect_binding(op, cap, replan=True)
        changed = dict(EDGE, host_key=OTHER_HOST_KEY)
        with patch.dict(self.admin.ctx['policy'], edge=changed), self.assertRaises(adm.Refusal) as e:
            self.admin.effect_binding(op, cap, replan=True)
        self.assertEqual(e.exception.code, 'binding')
        done, _ = self.execute(op['id'], removal_answers())
        self.assertEqual(done['state'], 'succeeded')

    def check_uncertain_removal(self, answer):
        op_id = self.ask('edge.preview.remove', {'id': SMOKE})['op']['id']
        done, fake = self.execute(op_id, {**removal_answers(), CLOSE: [CLOSE_PLAN, answer]})
        self.assertEqual(fake.requests(), [(LIST, {}, False), (CLOSE, {'hostname': SMOKE}, True),
                                           (CLOSE, {'hostname': SMOKE}, False)])
        self.assertEqual(done['state'], 'unknown')
        self.assertEqual(done['steps'][-1]['state'], 'unknown')
        self.assertEqual(self.admin.result(op_id, 1)['outcome'], 'unknown')
        self.assertEqual(self.admin._readback(done)['state'], 'unknown')

    def test_lost_close_answer_stays_unknown(self):
        self.check_uncertain_removal((255, b''))

    def test_unreadable_close_answer_stays_unknown(self):
        self.check_uncertain_removal((0, b'{'))

    def test_removal_needs_the_owners_instruction_and_waits_for_the_lock(self):
        with self.assertRaises(adm.Refusal) as e:
            self.admin.request({'v': 3, 'capability': 'edge.preview.remove', 'args': {'id': SMOKE},
                                'client_ref': 'close-preview'}, self.integration())
        self.assertEqual(e.exception.code, 'source')
        with self.assertRaises(adm.Refusal) as denied:
            self.ask('edge.preview.remove', {'id': SMOKE}, who=MONITOR)
        self.assertEqual(denied.exception.code, 'peer')
        self.assertEqual(self.store.list(), [])
        first = self.ask('edge.preview.remove', {'id': SMOKE})
        self.assertEqual(first['run'], 'detached')
        launch = next(a for a in self.runner.argvs if a[0] == 'systemd-run')
        self.assertIn('--no-block', launch)
        self.assertIn('--property=IPAddressAllow=127.0.0.53 198.51.100.48', launch)
        asked = self.ask('edge.preview.remove', {'id': OTHER})
        self.assertEqual((asked['run'], asked['waiting_on']), ('waiting', [first['op']['id']]))
        self.assertEqual(self.store.read(asked['op']['id'])['state'], 'planned')
        done, _ = self.execute(first['op']['id'], removal_answers())
        self.assertEqual(done['state'], 'succeeded')
        waited = self.store.read(asked['op']['id'])
        self.assertEqual(waited['state'], 'running')
        self.assertNotIn('waiting_on', waited)
        done, _ = self.execute(waited['id'], removal_answers(before=False))
        self.assertEqual(done['state'], 'succeeded')

    def test_without_an_edge_in_the_policy_nothing_is_planned_or_recorded(self):
        self.use_policy({})
        for cap_id in edge.ROWS:
            args = ({'id': SMOKE} if cap_id.endswith('remove') else
                    dict(caps.get(cap_id).positive[0]) if cap_id in edge.RELEASE_ROWS else {})
            with self.subTest(cap_id), self.assertRaises(adm.Refusal) as e:
                self.ask(cap_id, args)
            expected = 'confirm_card' if cap_id in edge.RELEASE_ROWS else 'edge_not_configured'
            self.assertEqual(e.exception.code, expected)
        self.assertEqual(self.store.list(), [])

    def test_local_session_setup_error_is_distinct_from_gateway_and_monitor_classifies_both(self):
        import types
        import om_monitor as mon
        from om_admin_exec import StepError
        step = {'capability': 'edge.health', 'args': {}, 'facts': edge.facts_for('edge.health', {}, EDGE)}
        with patch.object(edge.tempfile, 'mkdtemp', side_effect=OSError('no space')):
            with self.assertRaises(StepError) as local_err:
                edge.edge_step(step, KEY)
        self.assertEqual(local_err.exception.code, 'local')
        created = []
        real_mkdtemp = edge.tempfile.mkdtemp
        def track_mkdtemp(*args, **kwargs):
            path = real_mkdtemp(*args, **kwargs)
            created.append(pathlib.Path(path))
            return path
        with patch.object(edge.tempfile, 'mkdtemp', side_effect=track_mkdtemp), \
                patch.object(edge, '_write_private', side_effect=OSError('write failed')):
            with self.assertRaises(StepError) as write_err:
                edge.edge_step(step, KEY)
        self.assertEqual(write_err.exception.code, 'local')
        self.assertEqual(len(created), 1)
        self.assertFalse(created[0].exists(), 'local setup failure cleans up private folder')
        for code, expected_level in (('gateway', 'FAIL'), ('local', 'UNKNOWN')):
            with self.subTest(code=code):
                fake_admin = types.SimpleNamespace(
                    policy={'edge': EDGE},
                    request=lambda *a, **k: {'op': {}, 'result': {'ok': False, 'code': code, 'error': code + ' error'}},
                )
                out = mon.collect_edge(lambda: fake_admin, lambda: MONITOR)
                self.assertEqual(out['findings'][0]['level'], expected_level)

    def test_post_staging_local_error_vs_post_dispatch_write_error_and_unlink_cleanup(self):
        from om_admin_exec import StepError
        step_health = {'capability': 'edge.health', 'args': {}, 'facts': edge.facts_for('edge.health', {}, EDGE)}
        # Local failure after key staging (before ssh starts) stays 'local', even if cleanup unlink raises OSError.
        with tempfile.TemporaryDirectory() as tmp, patch.object(edge, 'TMP', tmp), \
                patch.object(c.subprocess, 'Popen', side_effect=OSError('cannot exec ssh')), \
                patch.object(edge.os, 'unlink', side_effect=OSError('unlink failed')):
            with self.assertRaises(StepError) as local_err:
                edge.edge_step(step_health, KEY)
        self.assertEqual(local_err.exception.code, 'local')

        remove_step = {'capability': 'edge.preview.remove', 'args': {'id': SMOKE},
                       'facts': edge.facts_for('edge.preview.remove', {'id': SMOKE}, EDGE)}

        # Post-dispatch OSError while reading reply on the actual unchecked close write stays 'gateway' (never 'local').
        fake_write = FakeSsh({LIST: listing(ROUTE), CLOSE: [CLOSE_PLAN, CLOSED]})
        real_os_read = os.read
        fail_read = {'on': False}
        write_calls = []

        @contextlib.contextmanager
        def write_popen(argv, *, env, stdin, stdout, stderr):
            pos = stdin.tell()
            req = json.load(stdin)
            stdin.seek(pos)
            write_calls.append((req['op'], req['check']))
            if req['op'] == CLOSE and not req['check']:
                r_fd, w_fd = os.pipe()
                os.write(w_fd, b'{')
                os.close(w_fd)
                fake_stdout = os.fdopen(r_fd, 'rb')
                fake_proc = Mock(stdout=fake_stdout)
                fake_proc.poll.return_value = None
                fail_read['on'] = True
                try:
                    yield fake_proc
                finally:
                    fail_read['on'] = False
                    fake_stdout.close()
                return
            with fake_write(argv, env=env, stdin=stdin, stdout=stdout, stderr=stderr) as proc:
                yield proc

        def guarded_read(fd, n):
            if fail_read['on']:
                raise OSError('EIO after dispatch')
            return real_os_read(fd, n)

        intent = {'dispatched': False}
        tok = ex.DISPATCH.set(intent)
        try:
            with tempfile.TemporaryDirectory() as tmp, patch.object(edge, 'TMP', tmp), \
                    patch.object(selectors, 'DefaultSelector', selectors.PollSelector), \
                    patch.object(c.subprocess, 'Popen', write_popen), \
                    patch.object(c.os, 'read', side_effect=guarded_read):
                with self.assertRaises(StepError) as write_err:
                    edge.edge_step(remove_step, KEY)
        finally:
            ex.DISPATCH.reset(tok)
        self.assertTrue(intent['dispatched'])
        self.assertEqual(write_calls, [(LIST, False), (CLOSE, True), (CLOSE, False)])
        self.assertEqual(write_err.exception.code, 'gateway')
        self.assertNotIn('nothing was sent', str(write_err.exception))

        # Post-close launch OSError (e.g. EAGAIN) on the final readback route.list stays 'gateway', never 'local'.
        fake_readback = FakeSsh(removal_answers())
        readback_calls = []

        @contextlib.contextmanager
        def readback_popen(argv, *, env, stdin, stdout, stderr):
            pos = stdin.tell()
            req = json.load(stdin)
            stdin.seek(pos)
            readback_calls.append((req['op'], req['check']))
            if len(readback_calls) == 4:
                raise OSError('EAGAIN launching readback ssh')
            with fake_readback(argv, env=env, stdin=stdin, stdout=stdout, stderr=stderr) as proc:
                yield proc

        intent2 = {'dispatched': False}
        tok2 = ex.DISPATCH.set(intent2)
        try:
            with tempfile.TemporaryDirectory() as tmp, patch.object(edge, 'TMP', tmp), \
                    patch.object(selectors, 'DefaultSelector', selectors.PollSelector), \
                    patch.object(c.subprocess, 'Popen', readback_popen):
                with self.assertRaises(StepError) as rb_err:
                    edge.edge_step(remove_step, KEY)
        finally:
            ex.DISPATCH.reset(tok2)
        self.assertTrue(intent2['dispatched'])
        self.assertEqual(readback_calls, [(LIST, False), (CLOSE, True), (CLOSE, False), (LIST, False)])
        self.assertEqual(rb_err.exception.code, 'gateway')
        self.assertNotIn('nothing was sent', str(rb_err.exception))


# ---------- ce-edge release verification and orchestration (access-free core) ----------

RELEASE_COMMIT = 'a' * 40
OTHER_COMMIT = 'b' * 40
TEST_TARGET = '192.0.2.2:20001'
LOCAL_ADDRS = ('192.0.2.2', '2001:db8::2')


def _make_edge_archive(version='0.1.4', commit=RELEASE_COMMIT, *,
                       tamper_member=None, omit=(), add_symlink=False,
                       version_override=None, commit_override=None) -> bytes:
    prefix = f'ce-edge-{version}'
    files = {
        'VERSION': (version_override if version_override is not None else version + '\n').encode(),
        'COMMIT': (commit_override if commit_override is not None else commit + '\n').encode(),
        'gateway.py': b'# synthetic gateway module\n',
    }
    for script in edge.EDGE_RELEASE_SCRIPTS:
        files[script] = f'#!/usr/bin/python3 -I\n# {script}\n'.encode()
    for name in omit:
        files.pop(name, None)

    sums_lines = [f'{hashlib.sha256(content).hexdigest()}  {rel}' for rel, content in sorted(files.items())]
    files['SHA256SUMS'] = ('\n'.join(sums_lines) + '\n').encode()
    if tamper_member and tamper_member in files:
        files[tamper_member] = files[tamper_member] + b'# tampered\n'

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as tar:
        dir_info = tarfile.TarInfo(prefix)
        dir_info.type = tarfile.DIRTYPE
        dir_info.mode = 0o755
        tar.addfile(dir_info)
        for rel, content in sorted(files.items()):
            info = tarfile.TarInfo(f'{prefix}/{rel}')
            info.size = len(content)
            info.mode = 0o755 if rel in edge.EDGE_RELEASE_SCRIPTS else 0o644
            tar.addfile(info, io.BytesIO(content))
        if add_symlink:
            sym = tarfile.TarInfo(f'{prefix}/evil-link')
            sym.type = tarfile.SYMTYPE
            sym.linkname = '/etc/passwd'
            tar.addfile(sym)
    return buf.getvalue()


def _fake_github_fetcher(tag='v0.1.4', commit=RELEASE_COMMIT, archive_bytes=None, *,
                         asset_sha256=None, body_sha256=None, draft=False, prerelease=True,
                         ref_commit=None):
    version = tag[1:]
    data = archive_bytes if archive_bytes is not None else _make_edge_archive(version, commit)
    digest = asset_sha256 or hashlib.sha256(data).hexdigest()
    body_digest = body_sha256 or digest
    name = f'ce-edge-{version}.tar.gz'
    release_doc = {
        'tag_name': tag,
        'draft': draft,
        'prerelease': prerelease,
        'body': f'SHA256 {body_digest}\n',
        'assets': [{'name': name, 'state': 'uploaded', 'digest': f'sha256:{digest}'}],
    }
    ref_doc = {'ref': f'refs/tags/{tag}', 'object': {'type': 'commit', 'sha': ref_commit or commit}}
    urls = {
        f'https://api.github.com/repos/j3w1/ce-edge/releases/tags/{tag}': json.dumps(release_doc).encode(),
        f'https://api.github.com/repos/j3w1/ce-edge/git/ref/tags/{tag}': json.dumps(ref_doc).encode(),
        f'https://github.com/j3w1/ce-edge/releases/download/{tag}/{name}': data,
    }

    def fetch(url, *, max_bytes, timeout):
        if url not in urls:
            raise edge.Refused('download', f'unexpected url {url}')
        return urls[url]

    return fetch, data, digest


def _attestation_ok(digest):
    def verify(archive_path, commit, *, tmp_dir):
        return [{'verificationResult': {'statement': {'subject': [{'digest': {'sha256': digest}}]}}}]
    return verify


class FakeReleaseTransport:
    def __init__(self, *, version='0.1.3', preflight_result=None, install_result=None,
                 status_result=None, undo_result=None, after_version=None, after_undo_version=None):
        self.version = version
        self.preflight_result = preflight_result if preflight_result is not None else {'state': 'ready'}
        self.install_result = install_result if install_result is not None else {'state': 'succeeded'}
        self.status_result = status_result
        self.undo_result = undo_result
        self.after_version = after_version
        self.after_undo_version = after_undo_version
        self.calls = []

    def probe_health(self):
        self.calls.append(('probe_health', self.version))
        return dict(HEALTH_OK, version=self.version)

    def preflight(self, version, commit):
        self.calls.append(('preflight', version, commit))
        if isinstance(self.preflight_result, BaseException):
            raise self.preflight_result
        return self.preflight_result

    def install_release(self, release, test_hostname, test_target, before_version):
        self.calls.append(('install_release', release['version'], release['commit'], test_hostname, test_target))
        if isinstance(self.install_result, BaseException):
            raise self.install_result
        if self.install_result.get('state') == 'succeeded':
            self.version = self.after_version if self.after_version is not None else release['version']
        return self.install_result

    def read_status(self, version, commit):
        self.calls.append(('read_status', version, commit))
        if isinstance(self.status_result, BaseException):
            raise self.status_result
        if isinstance(self.status_result, dict) and self.status_result.get('state') == 'succeeded':
            self.version = self.after_version if self.after_version is not None else version
        return self.status_result

    def undo_release(self, version, commit, before_version):
        self.calls.append(('undo_release', version, commit, before_version))
        if isinstance(self.undo_result, BaseException):
            raise self.undo_result
        if self.undo_result is not None:
            if self.undo_result.get('ok') and self.after_undo_version is not None:
                self.version = self.after_undo_version
            return self.undo_result
        self.version = self.after_undo_version if self.after_undo_version is not None else before_version
        return {'ok': True, 'version': self.version}


class EdgeReleaseCoreTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.tmp = pathlib.Path(t.name)
        self.default_archive = _make_edge_archive('0.1.4', RELEASE_COMMIT)
        self.default_digest = hashlib.sha256(self.default_archive).hexdigest()
        self.args = {'tag': 'v0.1.4', 'commit': RELEASE_COMMIT,
                     'archive_sha256': self.default_digest,
                     'test_hostname': SMOKE, 'test_target': TEST_TARGET}

    def _run(self, transport, *, args=None, fetch=None, verify=None, allowed=LOCAL_ADDRS, digest=None):
        dispatched = []
        run_args = dict(args if args is not None else self.args)
        if digest is not None:
            run_args['archive_sha256'] = digest
        result = edge.run_edge_release_install(
            run_args,
            transport,
            allowed_addresses=allowed,
            fetch_bytes=fetch,
            verify_attestation=verify,
            tmp_dir=str(self.tmp),
            dispatch=dispatched.append,
        )
        return result, dispatched

    def test_args_and_version_validation(self):
        parsed = edge.check_release_args(self.args, allowed_addresses=LOCAL_ADDRS)
        self.assertEqual(parsed['version'], '0.1.4')
        self.assertEqual(parsed['archive_sha256'], self.default_digest)
        self.assertEqual(parsed['test_target'], TEST_TARGET)

        for bad in (
            dict(self.args, tag='v0.1.1'),
            dict(self.args, tag='0.1.4'),
            dict(self.args, commit='abc'),
            dict(self.args, archive_sha256='not-a-sha256'),
            dict(self.args, test_hostname='not-a-domain'),
            dict(self.args, test_target='198.51.100.9:20001'),  # not in LOCAL_ADDRS
            dict(self.args, test_target='192.0.2.2:0'),
            dict(self.args, test_target='192.0.2.2:020001'),
            {k: v for k, v in self.args.items() if k != 'commit'},
            {k: v for k, v in self.args.items() if k != 'archive_sha256'},
        ):
            with self.assertRaises(edge.Refused):
                edge.check_release_args(bad, allowed_addresses=LOCAL_ADDRS)

        self.assertEqual(edge.check_edge_upgrade('0.1.3', '0.1.4'), ((0, 1, 3), (0, 1, 4)))
        for cur, nxt in (('0.1.4', '0.1.4'), ('0.1.4', '0.1.3'), ('0.1.1', '0.1.4'), ('0.1.2', '0.1.1')):
            with self.assertRaises(edge.Refused):
                edge.check_edge_upgrade(cur, nxt)

        undo_parsed = edge.check_undo_args({'tag': 'v0.1.4', 'commit': RELEASE_COMMIT, 'expected_previous': '0.1.3'})
        self.assertEqual(undo_parsed['expected_previous'], '0.1.3')
        for bad_undo in (
            {'tag': 'v0.1.4', 'commit': RELEASE_COMMIT, 'expected_previous': '0.1.4'},
            {'tag': 'v0.1.4', 'commit': RELEASE_COMMIT, 'expected_previous': '0.1.5'},
            {'tag': 'v0.1.4', 'commit': RELEASE_COMMIT, 'expected_previous': '0.1.1'},
            {'tag': 'v0.1.1', 'commit': RELEASE_COMMIT, 'expected_previous': '0.1.0'},
        ):
            with self.assertRaises(edge.Refused):
                edge.check_undo_args(bad_undo)

    def test_tampered_checksum_refused_before_any_copy(self):
        # Case 1: downloaded bytes do not match GitHub/confirmed digest.
        fetch, _, _ = _fake_github_fetcher(archive_bytes=self.default_archive, asset_sha256='0' * 64)
        transport = FakeReleaseTransport()
        dispatched = []
        with self.assertRaises(ex.StepError) as err:
            edge.run_edge_release_install(
                dict(self.args, archive_sha256='0' * 64), transport, allowed_addresses=LOCAL_ADDRS,
                fetch_bytes=fetch, verify_attestation=_attestation_ok('0' * 64),
                tmp_dir=str(self.tmp), dispatch=dispatched.append,
            )
        self.assertEqual(err.exception.code, 'checksum')
        self.assertTrue(err.exception.definite)
        self.assertEqual(transport.calls, [])
        self.assertEqual(dispatched, [])
        self.assertEqual(list(self.tmp.iterdir()), [])

        # Case 2: confirmed archive_sha256 argument does not match GitHub asset digest.
        fetch2, _, digest2 = _fake_github_fetcher(archive_bytes=self.default_archive)
        with self.assertRaises(ex.StepError) as err2:
            edge.run_edge_release_install(
                dict(self.args, archive_sha256='e' * 64), transport, allowed_addresses=LOCAL_ADDRS,
                fetch_bytes=fetch2, verify_attestation=_attestation_ok(digest2),
                tmp_dir=str(self.tmp), dispatch=dispatched.append,
            )
        self.assertEqual(err2.exception.code, 'checksum')
        self.assertEqual(transport.calls, [])
        self.assertEqual(dispatched, [])

    def test_invalid_provenance_refused_before_any_copy(self):
        fetch, _, _ = _fake_github_fetcher(archive_bytes=self.default_archive)
        transport = FakeReleaseTransport()
        dispatched = []
        with self.assertRaises(ex.StepError) as err:
            edge.run_edge_release_install(
                self.args, transport, allowed_addresses=LOCAL_ADDRS,
                fetch_bytes=fetch, verify_attestation=_attestation_ok('f' * 64),
                tmp_dir=str(self.tmp), dispatch=dispatched.append,
            )
        self.assertEqual(err.exception.code, 'provenance')
        self.assertTrue(err.exception.definite)
        self.assertEqual(transport.calls, [])
        self.assertEqual(dispatched, [])
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_archive_integrity_refused_before_any_copy(self):
        for kwargs, code in (
            ({'tamper_member': 'gateway.py'}, 'checksum'),
            ({'version_override': '0.1.3\n'}, 'archive'),
            ({'commit_override': OTHER_COMMIT + '\n'}, 'archive'),
            ({'omit': ('scripts/undo.py',)}, 'archive'),
            ({'add_symlink': True}, 'archive'),
        ):
            data = _make_edge_archive('0.1.4', RELEASE_COMMIT, **kwargs)
            fetch, _, digest = _fake_github_fetcher(archive_bytes=data)
            transport = FakeReleaseTransport()
            dispatched = []
            with self.assertRaises(ex.StepError) as err:
                edge.run_edge_release_install(
                    dict(self.args, archive_sha256=digest), transport, allowed_addresses=LOCAL_ADDRS,
                    fetch_bytes=fetch, verify_attestation=_attestation_ok(digest),
                    tmp_dir=str(self.tmp), dispatch=dispatched.append,
                )
            self.assertEqual(err.exception.code, code, str(kwargs))
            self.assertEqual(transport.calls, [])
            self.assertEqual(dispatched, [])

    def test_draft_and_commit_mismatch_refused(self):
        for extra in ({'draft': True}, {'ref_commit': OTHER_COMMIT}):
            fetch, _, digest = _fake_github_fetcher(archive_bytes=self.default_archive, **extra)
            transport = FakeReleaseTransport()
            with self.assertRaises(ex.StepError) as err:
                self._run(transport, fetch=fetch, verify=_attestation_ok(digest), digest=digest)
            self.assertEqual(err.exception.code, 'release')
            self.assertEqual(transport.calls, [])

    def test_happy_path_install_and_version_readback(self):
        fetch, _, digest = _fake_github_fetcher(archive_bytes=self.default_archive, prerelease=True)
        transport = FakeReleaseTransport(version='0.1.3')
        result, dispatched = self._run(transport, fetch=fetch, verify=_attestation_ok(digest), digest=digest)
        self.assertEqual(dispatched, ['edge.release.install'])
        self.assertEqual(result['native']['before_version'], '0.1.3')
        self.assertEqual(result['native']['version'], '0.1.4')
        self.assertEqual(result['native']['archive_sha256'], digest)
        self.assertEqual([c[0] for c in transport.calls],
                         ['probe_health', 'preflight', 'install_release', 'probe_health'])
        # Public verdict carries versions and result only — never addresses, hostnames, or key names.
        for forbidden in (EDGE['address'], SMOKE, TEST_TARGET, 'gateway-owner-key', 'gateway-key'):
            self.assertNotIn(forbidden, result['verdict'])
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_preflight_busy_exists_and_interrupted_refuse_without_copy_or_undo(self):
        fetch, _, digest = _fake_github_fetcher(archive_bytes=self.default_archive)
        for state in ('busy', 'exists', 'sudo_denied', 'interrupted'):
            transport = FakeReleaseTransport(version='0.1.3', preflight_result={'state': state, 'message': state})
            dispatched = []
            with self.assertRaises(ex.StepError) as err:
                edge.run_edge_release_install(
                    self.args, transport, allowed_addresses=LOCAL_ADDRS,
                    fetch_bytes=fetch, verify_attestation=_attestation_ok(digest),
                    tmp_dir=str(self.tmp), dispatch=dispatched.append,
                )
            self.assertEqual(err.exception.code, state)
            self.assertTrue(err.exception.definite)
            if state == 'interrupted':
                self.assertIn('edge.release.undo', str(err.exception))
            self.assertEqual(dispatched, [])
            self.assertEqual([c[0] for c in transport.calls], ['probe_health', 'preflight'])

    def test_non_upgrade_refused_after_clean_preflight_and_interrupted_wins(self):
        fetch, _, digest = _fake_github_fetcher(archive_bytes=self.default_archive)
        transport = FakeReleaseTransport(version='0.1.4')
        with self.assertRaises(ex.StepError) as err:
            self._run(transport, fetch=fetch, verify=_attestation_ok(digest), digest=digest)
        self.assertEqual(err.exception.code, 'version')
        self.assertEqual([c[0] for c in transport.calls], ['probe_health', 'preflight'])

        # If gateway restarted after activation (reporting 0.1.4), interrupted preflight wins over non-upgrade.
        t_int = FakeReleaseTransport(version='0.1.4', preflight_result={'state': 'interrupted'})
        with self.assertRaises(ex.StepError) as err_i:
            self._run(t_int, fetch=fetch, verify=_attestation_ok(digest), digest=digest)
        self.assertEqual(err_i.exception.code, 'interrupted')
        self.assertTrue(err_i.exception.definite)

    def test_busy_before_install_changes_does_not_trigger_undo(self):
        fetch, _, digest = _fake_github_fetcher(archive_bytes=self.default_archive)
        transport = FakeReleaseTransport(
            version='0.1.3',
            install_result={'state': 'busy', 'changed': False, 'stage': 'install'},
        )
        with self.assertRaises(ex.StepError) as err:
            self._run(transport, fetch=fetch, verify=_attestation_ok(digest), digest=digest)
        self.assertEqual(err.exception.code, 'busy')
        self.assertTrue(err.exception.definite)
        self.assertEqual([c[0] for c in transport.calls], ['probe_health', 'preflight', 'install_release'])

    def test_failure_after_install_triggers_undo_and_verifies_previous_version(self):
        fetch, _, digest = _fake_github_fetcher(archive_bytes=self.default_archive)
        transport = FakeReleaseTransport(
            version='0.1.3',
            install_result={'state': 'failed', 'changed': True, 'stage': 'switch-on'},
        )
        with self.assertRaises(ex.StepError) as err:
            self._run(transport, fetch=fetch, verify=_attestation_ok(digest), digest=digest)
        self.assertEqual(err.exception.code, 'rolled_back')
        self.assertTrue(err.exception.definite)
        self.assertEqual([c[0] for c in transport.calls],
                         ['probe_health', 'preflight', 'install_release', 'undo_release', 'probe_health'])

    def test_test_server_vanishing_triggers_remote_self_undo(self):
        # When the local test server vanishes with the connection, switch-on fails and the detached
        # gateway unit undoes by itself; read_status + edge.health confirm the previous version.
        fetch, _, digest = _fake_github_fetcher(archive_bytes=self.default_archive)
        transport = FakeReleaseTransport(
            version='0.1.3',
            install_result=OSError('connection dropped alongside test server'),
            status_result={'schema': 1, 'state': 'rolled_back', 'stage': 'switch_on_failed',
                           'changed': True, 'before_version': '0.1.3', 'target_version': '0.1.4',
                           'after_version': '0.1.3', 'error_code': 'switch_on_failed'},
        )
        with self.assertRaises(ex.StepError) as err:
            self._run(transport, fetch=fetch, verify=_attestation_ok(digest), digest=digest)
        self.assertEqual(err.exception.code, 'rolled_back')
        self.assertTrue(err.exception.definite)
        self.assertEqual([c[0] for c in transport.calls],
                         ['probe_health', 'preflight', 'install_release', 'read_status', 'probe_health'])

    def test_version_readback_mismatch_triggers_undo(self):
        fetch, _, digest = _fake_github_fetcher(archive_bytes=self.default_archive)
        transport = FakeReleaseTransport(version='0.1.3', after_version='0.1.3')
        with self.assertRaises(ex.StepError) as err:
            self._run(transport, fetch=fetch, verify=_attestation_ok(digest), digest=digest)
        self.assertEqual(err.exception.code, 'rolled_back')
        self.assertTrue(err.exception.definite)
        self.assertEqual([c[0] for c in transport.calls],
                         ['probe_health', 'preflight', 'install_release', 'probe_health', 'undo_release', 'probe_health'])

    def test_failed_undo_leaves_outcome_unknown(self):
        fetch, _, digest = _fake_github_fetcher(archive_bytes=self.default_archive)
        transport = FakeReleaseTransport(
            version='0.1.3',
            install_result={'state': 'failed', 'changed': True, 'stage': 'switch-on'},
            undo_result={'ok': True, 'version': '0.1.4'},
        )
        with self.assertRaises(ex.StepError) as err:
            self._run(transport, fetch=fetch, verify=_attestation_ok(digest), digest=digest)
        self.assertEqual(err.exception.code, 'rollback_incomplete')
        self.assertFalse(err.exception.definite)

    def test_mid_flight_disconnect_recovers_interrupted_or_unknown(self):
        fetch, _, digest = _fake_github_fetcher(archive_bytes=self.default_archive)

        # Remote runner self-completed after SSH dropped -> verified via read_status + edge.health.
        t_ok = FakeReleaseTransport(
            version='0.1.3',
            install_result=OSError('connection reset'),
            status_result={'state': 'succeeded'},
        )
        result, _ = self._run(t_ok, fetch=fetch, verify=_attestation_ok(digest), digest=digest)
        self.assertEqual(result['native']['version'], '0.1.4')
        self.assertEqual([c[0] for c in t_ok.calls],
                         ['probe_health', 'preflight', 'install_release', 'read_status', 'probe_health'])

        # Gateway restarted mid-install: status.json says running while unit is gone -> interrupted (definite=True so undo is unblocked).
        t_int = FakeReleaseTransport(
            version='0.1.3',
            install_result=OSError('connection reset'),
            status_result={'state': 'interrupted', 'stage': 'switch-on', 'changed': True},
        )
        with self.assertRaises(ex.StepError) as err_int:
            self._run(t_int, fetch=fetch, verify=_attestation_ok(digest), digest=digest)
        self.assertEqual(err_int.exception.code, 'interrupted')
        self.assertTrue(err_int.exception.definite)
        self.assertIn('edge.release.undo', str(err_int.exception))

        # exists, running, and unrecognized states never trigger undo (a1.11 + unknown-state guard).
        for outcome, expected_code, expected_def in (
            ({'state': 'exists'}, 'exists', True),
            ({'state': 'running'}, 'gateway', False),
            ({'state': 'unrecognized_state'}, 'gateway', False),
        ):
            t_no_undo = FakeReleaseTransport(version='0.1.3', install_result=outcome)
            with self.assertRaises(ex.StepError) as err_nu:
                self._run(t_no_undo, fetch=fetch, verify=_attestation_ok(digest), digest=digest)
            self.assertEqual(err_nu.exception.code, expected_code)
            self.assertEqual(err_nu.exception.definite, expected_def)
            self.assertEqual([c[0] for c in t_no_undo.calls], ['probe_health', 'preflight', 'install_release'])

        # Remote status unreachable after SSH dropped -> unknown (definite=False).
        t_unk = FakeReleaseTransport(
            version='0.1.3',
            install_result=OSError('connection reset'),
            status_result=OSError('still unreachable'),
        )
        with self.assertRaises(ex.StepError) as err_unk:
            self._run(t_unk, fetch=fetch, verify=_attestation_ok(digest), digest=digest)
        self.assertEqual(err_unk.exception.code, 'gateway')
        self.assertFalse(err_unk.exception.definite)

    def test_fixed_undo_action_happy_path_and_refusals(self):
        undo_args = {'tag': 'v0.1.4', 'commit': RELEASE_COMMIT, 'expected_previous': '0.1.3'}
        dispatched = []
        transport = FakeReleaseTransport(version='0.1.4')
        out = edge.run_edge_release_undo(undo_args, transport, dispatch=dispatched.append)
        self.assertEqual(dispatched, ['edge.release.undo'])
        self.assertEqual(out['native']['before_version'], '0.1.4')
        self.assertEqual(out['native']['version'], '0.1.3')
        self.assertEqual([c[0] for c in transport.calls], ['probe_health', 'undo_release', 'probe_health'])

        # Refuses when gateway reports a different version (checks read_status only when at expected_previous).
        t_wrong = FakeReleaseTransport(version='0.1.3')
        dispatched2 = []
        with self.assertRaises(ex.StepError) as err_w:
            edge.run_edge_release_undo(undo_args, t_wrong, dispatch=dispatched2.append)
        self.assertEqual(err_w.exception.code, 'version')
        self.assertEqual(dispatched2, [])
        self.assertEqual([c[0] for c in t_wrong.calls], ['probe_health', 'read_status'])

        t_unrelated = FakeReleaseTransport(version='0.1.5')
        with self.assertRaises(ex.StepError) as err_u:
            edge.run_edge_release_undo(undo_args, t_unrelated, dispatch=[].append)
        self.assertEqual(err_u.exception.code, 'version')
        self.assertEqual([c[0] for c in t_unrelated.calls], ['probe_health'])

        # Refuses when release package or gateway state is missing.
        t_miss = FakeReleaseTransport(version='0.1.4', undo_result={'ok': False, 'code': 'missing_package'})
        with self.assertRaises(ex.StepError) as err_m:
            edge.run_edge_release_undo(undo_args, t_miss, dispatch=[].append)
        self.assertEqual(err_m.exception.code, 'missing_package')
        self.assertTrue(err_m.exception.definite)

        # Allows recovery of an interrupted pending-only install where edge.health still reports expected_previous.
        t_pending = FakeReleaseTransport(
            version='0.1.3',
            status_result={'state': 'interrupted', 'changed': False,
                           'before_version': '0.1.3', 'target_version': '0.1.4'},
        )
        out_p = edge.run_edge_release_undo(undo_args, t_pending, dispatch=[].append)
        self.assertEqual(out_p['native']['version'], '0.1.3')
        self.assertEqual([c[0] for c in t_pending.calls], ['probe_health', 'read_status', 'undo_release', 'probe_health'])

    def test_step1_and_step2_isolation_policy_and_credential_guards(self):
        # Older admin.json without edge_release keeps working.
        older = adm.validate_policy({'schema_version': 1, 'owner': OWNER, 'edge': EDGE}, REGISTERED)
        self.assertIsNone(older['edge_release'])
        with_rel = adm.validate_policy(
            {'schema_version': 1, 'owner': OWNER, 'edge': EDGE, 'edge_release': {'user': 'owner_login'}},
            REGISTERED,
        )
        self.assertEqual(with_rel['edge_release'], {'user': 'owner_login'})
        # edge_release without edge is refused.
        with self.assertRaises(adm.Refusal):
            adm.validate_policy({'schema_version': 1, 'owner': OWNER, 'edge': None,
                                 'edge_release': {'user': 'owner_login'}}, REGISTERED)

        # Missing edge_release refuses cleanly at plan time.
        with self.assertRaises(families.PlanError) as pe:
            edge.PLANNERS['edge.release.install'](self.args, {'policy': {'edge': EDGE}, 'local_addresses': LOCAL_ADDRS})
        self.assertEqual(pe.exception.code, 'edge_release_not_configured')

        # Step 1 verify unit has NO credentials and denies LOCAL_NETWORKS (cannot reach gateway).
        argv1 = edge.verify_release_argv('v0.1.4', RELEASE_COMMIT, self.default_digest)
        self.assertFalse(any('LoadCredential=' in a for a in argv1), argv1)
        self.assertIn('--property=DynamicUser=yes', argv1)
        self.assertIn('--property=ProtectHome=yes', argv1)
        self.assertIn('--property=IPAddressAllow=127.0.0.53', argv1)
        self.assertIn('--property=IPAddressDeny=' + ' '.join(adm.LOCAL_NETWORKS), argv1)

        # Step 2 and undo close all public/local addresses except the pinned gateway IP;
        # the 3 restricted edge rows keep their existing network and credential properties unchanged.
        with patch.object(edge, 'allowed_address', return_value=(EDGE['address'],)), \
                patch.object(families, 'network_allow', return_value=(EDGE['address'],)):
            for cap_id in ('edge.release.install', 'edge.release.undo'):
                props = adm.govx_props('op-0123456789ab', 1, caps.get(cap_id))
                self.assertIn('IPAddressDeny=any', props)
                self.assertIn('IPAddressAllow=' + EDGE['address'], props)
                self.assertFalse(any('127.0.0.53' in p for p in props), props)
                self.assertIn('LoadCredential=gateway-owner-key:/run/om-admin/credential.sock', props)
            for cap_id in edge.RESTRICTED_ROWS:
                props = adm.govx_props('op-0123456789ab', 1, caps.get(cap_id))
                self.assertIn('IPAddressAllow=127.0.0.53 ' + EDGE['address'], props)
                self.assertIn('IPAddressDeny=' + ' '.join(adm.LOCAL_NETWORKS), props)
                self.assertNotIn('IPAddressDeny=any', props)
                self.assertFalse(any('gateway-owner-key' in p for p in props), props)
                # Restricted rows can never obtain gateway-owner-key from om_admin_credential.
                with self.assertRaises(cred.Refused):
                    cred.native_payload(cap_id, 'gateway-owner-key')

        # Step 2 re-verifies staged edge-archive against confirmed archive_sha256 before any SSH call.
        step2 = {
            'capability': 'edge.release.install',
            'args': self.args,
            'facts': edge.facts_for('edge.release.install', self.args, EDGE, {'user': 'owner_login'},
                                    allowed_addresses=LOCAL_ADDRS),
        }
        transport = FakeReleaseTransport(version='0.1.3')
        creds = {'gateway-key': KEY, 'edge-archive': b'tampered-bytes'}
        with self.assertRaises(ex.StepError) as err_s2:
            edge.edge_release_step(step2, KEY, read_credential=creds.__getitem__, transport=transport)
        self.assertEqual(err_s2.exception.code, 'checksum')
        self.assertEqual(transport.calls, [])

    def test_real_credential_address_parsing_and_staged_delivery(self):
        # a1.5: edge-archive passes om_admin_credential.parse_address and staged delivery.
        unit = 'om-govx-0123456789ab-1.service'
        parsed_unit, parsed_cred = cred.parse_address(f'\0deadbeef/unit/{unit}/edge-archive'.encode())
        self.assertEqual((parsed_unit, parsed_cred), (unit, 'edge-archive'))

    def test_confirm_card_required_for_release_install_and_undo(self):
        # a1.1: both rows are listed in om_decisions.CONFIRM and refused without a verified card.
        import om_admin_store as st
        import om_decisions as decisions
        store = st.Store(self.tmp / 'admin-store')
        admin_inst = adm.Admin(store=store, registered=REGISTERED)
        for cap_id, args in (
            ('edge.release.install', self.args),
            ('edge.release.undo', {'tag': 'v0.1.4', 'commit': RELEASE_COMMIT, 'expected_previous': '0.1.3'}),
        ):
            row = decisions.confirm_row(cap_id, args)
            self.assertIsNotNone(row, cap_id)
            self.assertIsNotNone(row[1], cap_id)
            for forbidden in (EDGE['address'], 'gateway-owner-key', 'gateway-key'):
                self.assertNotIn(forbidden, row[1])
            with self.assertRaises(adm.Refusal) as err:
                admin_inst._admit(caps.get(cap_id), args, {'kind': 'owner', 'peer': 'owner'},
                                  {'kind': 'owner'}, 'ref-1', card=None)
            self.assertEqual(err.exception.code, 'confirm_card')

    def test_isolated_step1_argv_and_bundle_provenance_and_body_digest_checks(self):
        # a1.3: isolated python3 -I bootstrap imports om_admin_fam_edge cleanly (usage exit 2 on bad args).
        argv = edge.verify_release_argv('v0.1.4', RELEASE_COMMIT, self.default_digest, as_root=False)
        done = subprocess.run(argv[:-1], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
        self.assertEqual(done.returncode, 2)
        self.assertIn('verify_release_cli', done.stderr)

        # a1.4: default provenance fetches public attestation bundle URL and passes --bundle to gh.
        fetch_base, data, digest = _fake_github_fetcher(archive_bytes=self.default_archive)
        att_url = f'https://api.github.com/repos/j3w1/ce-edge/attestations/sha256:{digest}'
        bundle_payload = json.dumps({'attestations': [{'bundle': {'mediaType': 'application/vnd.dev.sigstore.bundle+json'}}]}).encode()

        def fetch_with_att(url, *, max_bytes, timeout):
            if url == att_url:
                return bundle_payload
            return fetch_base(url, max_bytes=max_bytes, timeout=timeout)

        seen_gh_argv = []
        def fake_gh_run(argv, **kwargs):
            seen_gh_argv.append(list(argv))
            proof = [{'verificationResult': {'statement': {'subject': [{'digest': {'sha256': digest}}]}}}]
            return subprocess.CompletedProcess(argv, 0, json.dumps(proof).encode(), b'')

        with patch.object(edge.subprocess, 'run', side_effect=fake_gh_run):
            verified = edge.fetch_and_verify_edge_release(
                'v0.1.4', RELEASE_COMMIT, expected_sha256=digest,
                fetch_bytes=fetch_with_att, tmp_dir=str(self.tmp),
            )
        self.assertEqual(verified['archive_sha256'], digest)
        self.assertEqual(len(seen_gh_argv), 1)
        self.assertIn('--bundle', seen_gh_argv[0])

        # a1.15: malformed or conflicting SHA256 lines in release notes are refused.
        for bad_body in (f'SHA256 {digest}\nSHA256 {"0" * 64}\n', 'SHA256 not-a-hex\n'):
            def fetch_bad_body(url, *, max_bytes, timeout, _body=bad_body):
                raw = fetch_base(url, max_bytes=max_bytes, timeout=timeout)
                if '/releases/tags/' in url:
                    doc = json.loads(raw.decode())
                    doc['body'] = _body
                    return json.dumps(doc).encode()
                return raw
            with self.assertRaises(edge.Refused) as err_b:
                edge.fetch_and_verify_edge_release(
                    'v0.1.4', RELEASE_COMMIT, expected_sha256=digest,
                    fetch_bytes=fetch_bad_body, verify_attestation=_attestation_ok(digest), tmp_dir=str(self.tmp),
                )
            self.assertEqual(err_b.exception.code, 'checksum')

    def test_real_remote_scripts_preflight_detached_runner_and_undo_authorization(self):
        # a1.2, a1.6, a1.7, a1.9, a1.10, a1.12: run the real remote scripts in a disposable temp dir.
        import fcntl, sys
        root = self.tmp / 'gw'
        releases = root / 'releases'
        state_dir = root / 'release-state'
        config_dir = root / 'etc'
        locks_dir = root / 'run'
        for d in (releases, state_dir, config_dir, locks_dir):
            d.mkdir(parents=True)
        route_lock = locks_dir / 'ce-edge.lock'
        tls_lock = locks_dir / 'tls.lock'
        route_lock.write_bytes(b'')
        tls_lock.write_bytes(b'')
        (config_dir / 'paths.json').write_text(json.dumps({'tls_lock': str(tls_lock)}), encoding='utf-8')
        fake_systemctl = root / 'systemctl'
        fake_systemctl.write_text('#!/bin/sh\nexit 3\n', encoding='utf-8')
        fake_systemctl.chmod(0o755)
        env = dict(os.environ, OM_EDGE_RELEASES_ROOT=str(releases), OM_EDGE_STATE_DIR=str(state_dir),
                   OM_EDGE_CONFIG_DIR=str(config_dir), OM_EDGE_ROUTE_LOCK=str(route_lock),
                   OM_EDGE_SYSTEMCTL=str(fake_systemctl), OM_EDGE_PYTHON=sys.executable)

        # a1.6: held tls_lock causes preflight to report busy even when route lock is free.
        fd = os.open(tls_lock, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            res = subprocess.run([sys.executable, '-I', '-c', edge._REMOTE_PREFLIGHT_SCRIPT,
                                  '0.1.4-' + RELEASE_COMMIT[:12], 'ce-edge-release-0.1.4-' + RELEASE_COMMIT[:12] + '.service'],
                                 stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env, timeout=15)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(json.loads(res.stdout)['state'], 'busy')
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

        # a1.2 + a1.10: real detached runner handles failing switch-on.py and runs undo.py automatically.
        rel_id = '0.1.4-' + RELEASE_COMMIT[:12]
        base = releases / rel_id
        pkg = base / 'ce-edge-0.1.4'
        (pkg / 'scripts').mkdir(parents=True)
        (pkg / 'VERSION').write_text('0.1.4\n', encoding='utf-8')
        (pkg / 'COMMIT').write_text(RELEASE_COMMIT + '\n', encoding='utf-8')
        (pkg / 'scripts/install.py').write_text('import sys; sys.exit(0)\n', encoding='utf-8')
        (pkg / 'scripts/check.py').write_text('import sys; sys.exit(0)\n', encoding='utf-8')
        (pkg / 'scripts/switch-on.py').write_text('import sys; sys.exit(1)\n', encoding='utf-8')
        (pkg / 'scripts/undo.py').write_text('print("After undo: 0.1.3")\n', encoding='utf-8')
        sums = '\n'.join(
            f'{hashlib.sha256((pkg / rel).read_bytes()).hexdigest()}  {rel}'
            for rel in ('VERSION', 'COMMIT', 'scripts/install.py', 'scripts/check.py', 'scripts/switch-on.py', 'scripts/undo.py')
        ) + '\n'
        (pkg / 'SHA256SUMS').write_text(sums, encoding='utf-8')

        run_det = subprocess.run(
            [sys.executable, '-I', '-c', edge._REMOTE_DETACHED_RUNNER,
             str(base), str(pkg), '0.1.3', '0.1.4', SMOKE, TEST_TARGET],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env, timeout=15,
        )
        self.assertEqual(run_det.returncode, 0, run_det.stderr)
        st_doc = json.loads((base / 'status.json').read_text('utf-8'))
        self.assertEqual(st_doc['state'], 'rolled_back')
        self.assertEqual(st_doc['after_version'], '0.1.3')

        # a1.7: real undo script refuses mismatched expected_previous BEFORE invoking undo.py.
        (state_dir / 'verified.json').write_text(json.dumps({
            'id': ['0.1.4', RELEASE_COMMIT],
            'before': {'files': {'VERSION': [420, '0.1.3\n']}},
        }), encoding='utf-8')
        undo_bad = subprocess.run(
            [sys.executable, '-I', '-c', edge._REMOTE_UNDO_SCRIPT,
             rel_id, '0.1.4', RELEASE_COMMIT, '0.1.2', 'ce-edge-release-' + rel_id + '.service'],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env, timeout=15,
        )
        self.assertEqual(undo_bad.returncode, 0, undo_bad.stderr)
        self.assertEqual(json.loads(undo_bad.stdout), {'ok': False, 'code': 'predecessor_mismatch'})

        # Matching expected_previous succeeds and updates status.json.
        undo_ok = subprocess.run(
            [sys.executable, '-I', '-c', edge._REMOTE_UNDO_SCRIPT,
             rel_id, '0.1.4', RELEASE_COMMIT, '0.1.3', 'ce-edge-release-' + rel_id + '.service'],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env, timeout=15,
        )
        self.assertEqual(undo_ok.returncode, 0, undo_ok.stderr)
        self.assertEqual(json.loads(undo_ok.stdout), {'ok': True, 'version': '0.1.3'})

        # a1.9: cross-target interrupted status is detected by preflight even when requesting another tag.
        (base / 'status.json').write_text(json.dumps({
            'schema': 1, 'state': 'running', 'stage': 'switch-on', 'changed': True,
            'before_version': '0.1.3', 'target_version': '0.1.4',
        }), encoding='utf-8')
        pre_other = subprocess.run(
            [sys.executable, '-I', '-c', edge._REMOTE_PREFLIGHT_SCRIPT,
             '0.1.5-' + OTHER_COMMIT[:12], 'ce-edge-release-0.1.5-' + OTHER_COMMIT[:12] + '.service'],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env, timeout=15,
        )
        self.assertEqual(pre_other.returncode, 0, pre_other.stderr)
        self.assertEqual(json.loads(pre_other.stdout)['state'], 'interrupted')

    def test_readback_reconciles_unknown_install_and_undo(self):
        # a1.8: real READBACK settles succeeded, failed/interrupted, or stays None when running.
        op_inst = {'capability': 'edge.release.install', 'plan': {'facts': {'version': '0.1.4', 'commit': RELEASE_COMMIT}}}
        t_ok = FakeReleaseTransport(version='0.1.3', status_result={'state': 'succeeded'})
        self.assertEqual(edge.readback_edge_release(op_inst, transport=t_ok), 'succeeded')
        t_int = FakeReleaseTransport(version='0.1.3', status_result={'state': 'interrupted'})
        self.assertEqual(edge.readback_edge_release(op_inst, transport=t_int), 'failed')
        t_run = FakeReleaseTransport(version='0.1.3', status_result={'state': 'running'})
        self.assertIsNone(edge.readback_edge_release(op_inst, transport=t_run))


if __name__ == '__main__':
    unittest.main()
