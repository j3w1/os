"""The ce-edge family of the CE administrator (family E), mocked.

A fake SSH process records the arguments, environment, files and JSON input and supplies replies.
The policy, the registry and the store are temporary files. No gateway is reached."""
import base64
import contextlib
import fcntl
import hashlib
import io
import json
import os
import pathlib
import selectors
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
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
import om_decisions as decisions
import test_confirm_cards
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
        self.assertEqual(rows, {HEALTH, 'edge.preview.list', 'edge.preview.remove', 'edge.release.install', 'edge.release.undo'})
        self.assertEqual(set(edge.ROWS), rows)
        for cap_id in edge.RESTRICTED_ROWS:
            cap = caps.get(cap_id)
            self.assertEqual((cap.profile, cap.audience), ('govx', ('gateway-key',)))
            self.assertEqual(families.steps()[cap_id], (edge.edge_step, 'gateway-key'))
            self.assertIs(families.planner(cap_id), edge.PLANNERS[cap_id])
            self.assertIsNone(families.launcher(cap_id))
            self.assertIs(edge.NETWORK[cap_id], edge.allowed_address)
        rel = caps.get('edge.release.install')
        self.assertEqual((rel.profile, rel.audience), ('govx', ('gateway-owner-key', 'gateway-key')))
        self.assertEqual(families.steps()['edge.release.install'], (edge.edge_release_step, 'gateway-owner-key'))
        self.assertIs(families.planner('edge.release.install'), edge.PLANNERS['edge.release.install'])
        self.assertIs(families.launcher('edge.release.install'), edge.launch_edge_release)
        self.assertIs(families.readback('edge.release.install'), edge.readback_edge_release)
        self.assertIs(edge.NETWORK['edge.release.install'], edge.allowed_address)
        undo = caps.get('edge.release.undo')
        self.assertEqual((undo.profile, undo.audience), ('govx', ('gateway-owner-key', 'gateway-key')))
        self.assertEqual(families.steps()['edge.release.undo'], (edge.edge_release_undo_step, 'gateway-owner-key'))
        self.assertIs(families.planner('edge.release.undo'), edge.PLANNERS['edge.release.undo'])
        self.assertIsNone(families.launcher('edge.release.undo'))
        self.assertIs(families.readback('edge.release.undo'), edge.readback_edge_release)
        self.assertIs(edge.NETWORK['edge.release.undo'], edge.allowed_address)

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
        for cap_id in edge.RESTRICTED_ROWS:
            args = {'id': SMOKE} if cap_id.endswith('remove') else {}
            with self.subTest(cap_id), self.assertRaises(adm.Refusal) as e:
                self.ask(cap_id, args)
            self.assertEqual(e.exception.code, 'edge_not_configured')
        sample_rel = {'tag': 'v0.1.4', 'commit': 'a' * 40, 'archive_sha256': 'b' * 64,
                      'test_hostname': SMOKE, 'test_target': '198.51.100.10:8080'}
        with self.assertRaises(adm.Refusal) as e:
            self.ask('edge.release.install', sample_rel)
        self.assertEqual(e.exception.code, 'confirm_card')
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


# ---------- governed gateway release install (Part 1: install + readback) ----------

EDGE_RELEASE_COMMIT = 'a' * 40
EDGE_RELEASE_POLICY = {'user': 'owner_edge'}
LOCAL_TEST_IP = '198.51.100.10'
LOCAL_TEST_TARGET = f'{LOCAL_TEST_IP}:18080'


def _make_release_archive(version='0.1.4', commit=EDGE_RELEASE_COMMIT, *, omit=(), extra=None,
                          prefix=None, add_symlink=False, version_text=None, commit_text=None) -> tuple[bytes, str]:
    root = prefix if prefix is not None else f'ce-edge-{version}'
    files = {
        'VERSION': (version_text if version_text is not None else version + '\n').encode('utf-8'),
        'COMMIT': (commit_text if commit_text is not None else commit + '\n').encode('utf-8'),
        'scripts/install.py': b'print("install")\n',
        'scripts/check.py': b'print("check")\n',
        'scripts/switch-on.py': b'print("switch-on")\n',
        'scripts/try.py': b'print("try")\n',
        'scripts/undo.py': b'print("undo")\n',
    }
    if extra:
        files.update(extra)
    for key in omit:
        files.pop(key, None)
    sums = ''.join(f'{hashlib.sha256(body).hexdigest()}  {name}\n' for name, body in sorted(files.items()))
    if 'SHA256SUMS' not in omit:
        files['SHA256SUMS'] = sums.encode('utf-8')
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as tar:
        if root:
            d = tarfile.TarInfo(root)
            d.type = tarfile.DIRTYPE
            d.mode = 0o755
            tar.addfile(d)
        for name, body in sorted(files.items()):
            info = tarfile.TarInfo(f'{root}/{name}' if root else name)
            info.size = len(body)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(body))
        if add_symlink:
            sym = tarfile.TarInfo(f'{root}/link')
            sym.type = tarfile.SYMTYPE
            sym.linkname = '/etc/passwd'
            tar.addfile(sym)
    data = buf.getvalue()
    return data, hashlib.sha256(data).hexdigest()


class EdgeReleaseVerificationTests(unittest.TestCase):
    def test_verify_archive_valid_and_rejects_bad_paths_symlinks_missing_scripts_and_wrong_identity(self):
        data, _ = _make_release_archive()
        self.assertEqual(edge.verify_edge_archive(data, '0.1.4', EDGE_RELEASE_COMMIT)['files'], 8)
        bad_cases = (
            _make_release_archive(prefix='other-0.1.4')[0],
            _make_release_archive(extra={'../escape': b'x'})[0],
            _make_release_archive(add_symlink=True)[0],
            _make_release_archive(omit=('scripts/undo.py',))[0],
            _make_release_archive(version_text='0.1.3\n')[0],
            _make_release_archive(commit_text='b' * 40 + '\n')[0],
            b'not-a-gzip-tar',
        )
        for payload in bad_cases:
            with self.assertRaises(edge.Refused) as err:
                edge.verify_edge_archive(payload, '0.1.4', EDGE_RELEASE_COMMIT)
            self.assertEqual(err.exception.code, 'archive')

    def test_fetch_and_verify_checks_tag_commit_sha256_and_public_attestation_bundle(self):
        data, sha = _make_release_archive()
        urls = {
            f'https://api.github.com/repos/{edge.EDGE_RELEASE_REPO}/git/ref/tags/v0.1.4':
                json.dumps({'ref': 'refs/tags/v0.1.4', 'object': {'type': 'commit', 'sha': EDGE_RELEASE_COMMIT}}).encode(),
            f'https://github.com/{edge.EDGE_RELEASE_REPO}/releases/download/v0.1.4/ce-edge-0.1.4.tar.gz': data,
            f'https://api.github.com/repos/{edge.EDGE_RELEASE_REPO}/attestations/sha256:{sha}':
                json.dumps({'attestations': [{'bundle': {'mediaType': 'application/vnd.dev.sigstore.bundle'}}]}).encode(),
        }
        seen_gh = {}
        def fake_fetch(url, *, max_bytes, timeout):
            return urls[url]
        def fake_gh_run(argv, **kw):
            seen_gh['argv'] = argv
            seen_gh['env'] = kw.get('env', {})
            bundle_idx = argv.index('--bundle')
            seen_gh['bundle_exists'] = pathlib.Path(argv[bundle_idx + 1]).is_file()
            proof = [{'verificationResult': {'statement': {'subject': [{'digest': {'sha256': sha}}]}}}]
            return subprocess.CompletedProcess(argv, 0, json.dumps(proof).encode(), b'')
        with tempfile.TemporaryDirectory() as tmp, patch.object(edge.subprocess, 'run', side_effect=fake_gh_run):
            res = edge.fetch_and_verify_edge_release('v0.1.4', EDGE_RELEASE_COMMIT, expected_sha256=sha,
                                                     fetch_bytes=fake_fetch, tmp_dir=tmp)
        self.assertEqual(res['archive_sha256'], sha)
        self.assertIn('--bundle', seen_gh['argv'])
        self.assertIn('--source-digest', seen_gh['argv'])
        self.assertTrue(seen_gh['bundle_exists'])
        self.assertNotIn('GH_TOKEN', seen_gh['env'])

        # Tampered archive bytes refused before attestation.
        bad_urls = dict(urls)
        bad_urls[f'https://github.com/{edge.EDGE_RELEASE_REPO}/releases/download/v0.1.4/ce-edge-0.1.4.tar.gz'] = data + b'x'
        with tempfile.TemporaryDirectory() as tmp, patch.object(edge.subprocess, 'run') as gh_run:
            with self.assertRaises(edge.Refused) as err:
                edge.fetch_and_verify_edge_release('v0.1.4', EDGE_RELEASE_COMMIT, expected_sha256=sha,
                                                   fetch_bytes=lambda u, **k: bad_urls[u], tmp_dir=tmp)
        self.assertEqual(err.exception.code, 'checksum')
        gh_run.assert_not_called()

        # Wrong tag commit refused.
        bad_ref = dict(urls)
        bad_ref[f'https://api.github.com/repos/{edge.EDGE_RELEASE_REPO}/git/ref/tags/v0.1.4'] = json.dumps(
            {'ref': 'refs/tags/v0.1.4', 'object': {'type': 'commit', 'sha': 'b' * 40}}).encode()
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(edge.Refused) as err:
                edge.fetch_and_verify_edge_release('v0.1.4', EDGE_RELEASE_COMMIT, expected_sha256=sha,
                                                   fetch_bytes=lambda u, **k: bad_ref[u], tmp_dir=tmp)
        self.assertEqual(err.exception.code, 'release')

        # Missing attestation bundle or wrong subject digest refused with provenance.
        no_att = dict(urls)
        no_att[f'https://api.github.com/repos/{edge.EDGE_RELEASE_REPO}/attestations/sha256:{sha}'] = json.dumps({'attestations': []}).encode()
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(edge.Refused) as err:
                edge.fetch_and_verify_edge_release('v0.1.4', EDGE_RELEASE_COMMIT, expected_sha256=sha,
                                                   fetch_bytes=lambda u, **k: no_att[u], tmp_dir=tmp)
        self.assertEqual(err.exception.code, 'provenance')
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(edge.Refused) as err:
                edge.fetch_and_verify_edge_release('v0.1.4', EDGE_RELEASE_COMMIT, expected_sha256=sha,
                                                   fetch_bytes=fake_fetch, tmp_dir=tmp,
                                                   verify_attestation=lambda *a, **k: [])
        self.assertEqual(err.exception.code, 'provenance')

    def test_upgrade_and_test_target_validation(self):
        self.assertEqual(edge.check_edge_upgrade('0.1.2', '0.1.4'), ((0, 1, 2), (0, 1, 4)))
        for old, new in (('0.1.4', '0.1.4'), ('0.1.4', '0.1.3'), ('0.1.1', '0.1.4'), ('0.1.2', '0.1.1')):
            with self.subTest(old=old, new=new), self.assertRaises(edge.Refused) as err:
                edge.check_edge_upgrade(old, new)
            self.assertEqual(err.exception.code, 'version')
        self.assertEqual(edge.check_test_target(LOCAL_TEST_TARGET, allowed_addresses={LOCAL_TEST_IP}), LOCAL_TEST_TARGET)
        for bad in ('198.51.100.99:8080', 'not-an-ip:8080', '198.51.100.10:0', '198.51.100.10:70000', '198.51.100.10'):
            with self.subTest(bad=bad), self.assertRaises(edge.Refused) as err:
                edge.check_test_target(bad, allowed_addresses={LOCAL_TEST_IP})
            self.assertEqual(err.exception.code, 'test_target')

    def test_verify_release_argv_uses_isolated_python_and_blocks_local_networks(self):
        argv = edge.verify_release_argv('v0.1.4', EDGE_RELEASE_COMMIT, 'c' * 64, as_root=True, unit='om-edge-verify-test.service')
        self.assertIn('--property=DynamicUser=yes', argv)
        self.assertIn('--property=IPAddressAllow=127.0.0.53', argv)
        self.assertTrue(any(a.startswith('--property=IPAddressDeny=') and '127.0.0.0/8' in a for a in argv))
        self.assertFalse(any('LoadCredential=' in a for a in argv))
        cmd = edge.verify_release_argv('bad-tag', EDGE_RELEASE_COMMIT, 'c' * 64, as_root=False)
        self.assertEqual(cmd[:4], ['/usr/bin/python3', '-I', '-B', '-c'])
        done = subprocess.run([sys.executable, *cmd[1:]], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
        self.assertEqual(done.returncode, 2)
        self.assertIn('format:', done.stderr)


class _FakeReleaseTransport:
    def __init__(self, *, healths, preflight_reply=None, install_reply=None, status_reply=None, undo_reply=None):
        self._healths = list(healths)
        self._preflight = preflight_reply if preflight_reply is not None else {'state': 'ready'}
        self._install = install_reply
        self._status = status_reply if status_reply is not None else {'state': 'missing'}
        self._undo = undo_reply
        self.calls = []

    def probe_health(self):
        self.calls.append('health')
        item = self._healths.pop(0) if len(self._healths) > 1 else self._healths[0]
        if isinstance(item, BaseException):
            raise item
        return item

    def preflight(self, version, commit, attempt_id=None, *, live_version=''):
        self.calls.append(('preflight', version, commit, attempt_id, live_version))
        return self._preflight

    def install_release(self, release, test_host, test_target, before_version, attempt_id=None):
        self.calls.append(('install', release['version'], test_host, test_target, before_version, attempt_id))
        if isinstance(self._install, BaseException):
            raise self._install
        return self._install

    def read_status(self, version, commit, attempt_id=None):
        self.calls.append(('status', version, commit, attempt_id))
        return self._status

    def undo_release(self, version, commit, expected_previous):
        self.calls.append(('undo', version, commit, expected_previous))
        if isinstance(self._undo, BaseException):
            raise self._undo
        return self._undo


class EdgeReleaseOrchestrationAndRemoteScriptTests(unittest.TestCase):
    def _args(self, sha):
        return {'tag': 'v0.1.4', 'commit': EDGE_RELEASE_COMMIT, 'archive_sha256': sha,
                'test_hostname': SMOKE, 'test_target': LOCAL_TEST_TARGET}

    def test_install_happy_path_pre_copy_refusal_self_undo_and_unknown_states(self):
        data, sha = _make_release_archive()
        dispatched = []
        tx = _FakeReleaseTransport(healths=[{'version': '0.1.2'}, {'version': '0.1.4'}],
                                   install_reply={'state': 'succeeded', 'changed': True, 'stage': 'done'})
        res = edge.run_edge_release_install(self._args(sha), tx, allowed_addresses={LOCAL_TEST_IP},
                                            dispatch=dispatched.append, verified_release={'archive_bytes': data})
        self.assertEqual(res['native']['version'], '0.1.4')
        self.assertEqual(dispatched, ['edge.release.install'])

        # Tampered staged archive refused before any gateway call.
        tx_bad = _FakeReleaseTransport(healths=[{'version': '0.1.2'}])
        with self.assertRaises(ex.StepError) as err:
            edge.run_edge_release_install(self._args(sha), tx_bad, allowed_addresses={LOCAL_TEST_IP},
                                          dispatch=dispatched.append, verified_release={'archive_bytes': data + b'!'})
        self.assertEqual((err.exception.code, err.exception.definite), ('checksum', True))
        self.assertEqual(tx_bad.calls, [])

        # Previous interrupted install blocks next install before copy.
        tx_int = _FakeReleaseTransport(healths=[{'version': '0.1.2'}], preflight_reply={'state': 'interrupted', 'status': {'state': 'interrupted'}})
        with self.assertRaises(ex.StepError) as err:
            edge.run_edge_release_install(self._args(sha), tx_int, allowed_addresses={LOCAL_TEST_IP},
                                          dispatch=dispatched.append, verified_release={'archive_bytes': data})
        self.assertEqual((err.exception.code, err.exception.definite), ('interrupted', True))
        self.assertIn('ADMIN.md', str(err.exception))

        # Detached runner self-undo cleanly restored previous version -> definite rolled_back.
        tx_rb = _FakeReleaseTransport(healths=[{'version': '0.1.2'}, {'version': '0.1.2'}],
                                      install_reply={'state': 'rolled_back', 'changed': True, 'stage': 'switch_on_failed'})
        with self.assertRaises(ex.StepError) as err:
            edge.run_edge_release_install(self._args(sha), tx_rb, allowed_addresses={LOCAL_TEST_IP},
                                          dispatch=dispatched.append, verified_release={'archive_bytes': data})
        self.assertEqual((err.exception.code, err.exception.definite), ('rolled_back', True))

        # Lost connection during install stays unknown (definite=False, no automatic undo).
        tx_lost = _FakeReleaseTransport(healths=[{'version': '0.1.2'}], install_reply=OSError('connection reset'))
        with self.assertRaises(ex.StepError) as err:
            edge.run_edge_release_install(self._args(sha), tx_lost, allowed_addresses={LOCAL_TEST_IP},
                                          dispatch=dispatched.append, verified_release={'archive_bytes': data})
        self.assertEqual((err.exception.code, err.exception.definite), ('gateway', False))

    def _run_remote(self, script, argv, env):
        done = subprocess.run([sys.executable, '-I', '-c', script, *argv],
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env, timeout=15)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout) if done.stdout.strip() else {}

    def test_remote_preflight_and_status_scripts_check_locks_and_affirmative_unit_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            releases, state_dir, cfg_dir = root / 'releases', root / 'release-state', root / 'etc'
            route_lock, tls_lock = root / 'route.lock', root / 'tls.lock'
            releases.mkdir(); state_dir.mkdir(); cfg_dir.mkdir()
            route_lock.write_text(''); tls_lock.write_text('')
            (cfg_dir / 'paths.json').write_text(json.dumps({'tls_lock': str(tls_lock)}))
            fake_sc = root / 'fake-systemctl'
            def set_systemctl(body):
                fake_sc.write_text('#!/bin/sh\n' + body + '\n')
                fake_sc.chmod(0o755)
            env = {'PATH': '/usr/bin:/bin', 'OM_EDGE_RELEASES_ROOT': str(releases), 'OM_EDGE_STATE_DIR': str(state_dir),
                   'OM_EDGE_CONFIG_DIR': str(cfg_dir), 'OM_EDGE_ROUTE_LOCK': str(route_lock), 'OM_EDGE_SYSTEMCTL': str(fake_sc)}
            attempt1, attempt2 = 'op-111111111111', 'op-222222222222'
            rel_id, unit = edge._remote_ids('0.1.4', EDGE_RELEASE_COMMIT, attempt1)

            set_systemctl('echo "LoadState=not-found"; echo "ActiveState=inactive"; exit 0')
            self.assertEqual(self._run_remote(edge._REMOTE_GATEWAY_SCRIPT, ['preflight', rel_id, unit], env)['state'], 'ready')

            # Same-release retry with a new attempt_id succeeds preflight even when an earlier attempt rolled back.
            old_dir = releases / rel_id
            old_dir.mkdir()
            (old_dir / 'status.json').write_text(json.dumps({
                'schema': 1, 'attempt_id': attempt1, 'commit': EDGE_RELEASE_COMMIT, 'state': 'rolled_back',
                'before_version': '0.1.2', 'target_version': '0.1.4', 'after_version': '0.1.2'}))
            rel_id2, unit2 = edge._remote_ids('0.1.4', EDGE_RELEASE_COMMIT, attempt2)
            self.assertEqual(self._run_remote(edge._REMOTE_GATEWAY_SCRIPT, ['preflight', rel_id2, unit2], env)['state'], 'ready')
            # Same attempt_id still returns exists.
            self.assertEqual(self._run_remote(edge._REMOTE_GATEWAY_SCRIPT, ['preflight', rel_id, unit], env)['state'], 'exists')
            (old_dir / 'status.json').unlink()
            old_dir.rmdir()

            # Held tls_lock -> busy.
            with open(tls_lock, 'rb') as f:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertEqual(self._run_remote(edge._REMOTE_GATEWAY_SCRIPT, ['preflight', rel_id, unit], env)['state'], 'busy')
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)

            # Unreadable paths.json -> busy.
            (cfg_dir / 'paths.json').write_text('{bad')
            self.assertEqual(self._run_remote(edge._REMOTE_GATEWAY_SCRIPT, ['preflight', rel_id, unit], env)['state'], 'busy')
            (cfg_dir / 'paths.json').write_text(json.dumps({'tls_lock': str(tls_lock)}))

            # Active gateway-wildcard.service -> busy.
            set_systemctl('if [ "$5" = "gateway-wildcard.service" ]; then echo "LoadState=loaded"; echo "ActiveState=activating"; else echo "LoadState=not-found"; echo "ActiveState=inactive"; fi; exit 0')
            self.assertEqual(self._run_remote(edge._REMOTE_GATEWAY_SCRIPT, ['preflight', rel_id, unit], env)['state'], 'busy')

            # Running status.json + nonzero systemctl show -> stays unknown (never falsely treated as stopped/interrupted!).
            prior = releases / '0.1.3-111111111111-op-000000000001'
            prior.mkdir()
            (prior / 'status.json').write_text(json.dumps({'schema': 1, 'attempt_id': 'op-000000000001',
                                                           'state': 'running', 'stage': 'switch-on', 'changed': True}))
            set_systemctl('exit 1')
            self.assertEqual(self._run_remote(edge._REMOTE_GATEWAY_SCRIPT, ['preflight', rel_id, unit], env)['state'], 'unknown')
            self.assertEqual(self._run_remote(edge._REMOTE_GATEWAY_SCRIPT, ['status', prior.name, f'ce-edge-release-{prior.name}.service'], env)['state'], 'unknown')

            # Running status.json + affirmative inactive unit -> interrupted (blocks next install).
            set_systemctl('echo "LoadState=loaded"; echo "ActiveState=inactive"; exit 0')
            self.assertEqual(self._run_remote(edge._REMOTE_GATEWAY_SCRIPT, ['preflight', rel_id, unit, '0.1.2'], env)['state'], 'interrupted')
            self.assertEqual(self._run_remote(edge._REMOTE_GATEWAY_SCRIPT, ['status', prior.name, f'ce-edge-release-{prior.name}.service'], env)['state'], 'interrupted')

            # Provably pre-activation interrupted prior attempt (changed=False, no pending/rollback, live == before_version)
            # is retired to failed on disk so both this retry AND a later upgrade (e.g. 0.1.4 -> 0.1.5) succeed preflight.
            (prior / 'status.json').write_text(json.dumps({
                'schema': 1, 'attempt_id': 'op-000000000001', 'state': 'running', 'stage': 'install',
                'changed': False, 'before_version': '0.1.2', 'target_version': '0.1.3'}))
            (state_dir / 'pending.json').write_text('{}')
            self.assertEqual(self._run_remote(edge._REMOTE_GATEWAY_SCRIPT, ['preflight', rel_id, unit, '0.1.2'], env)['state'], 'interrupted')
            (state_dir / 'pending.json').unlink()
            self.assertEqual(self._run_remote(edge._REMOTE_GATEWAY_SCRIPT, ['preflight', rel_id, unit, '0.1.2'], env)['state'], 'ready')
            retired_st = json.loads((prior / 'status.json').read_text('utf-8'))
            self.assertEqual((retired_st['state'], retired_st['error_code'], retired_st['changed']),
                             ('failed', 'interrupted_pre_activation', False))
            # Subsequent upgrade after gateway advances to 0.1.4 is NOT deadlocked by the retired 0.1.2 entry.
            rel_id3, unit3 = edge._remote_ids('0.1.5', EDGE_RELEASE_COMMIT, 'op-333333333333')
            self.assertEqual(self._run_remote(edge._REMOTE_GATEWAY_SCRIPT, ['preflight', rel_id3, unit3, '0.1.4'], env)['state'], 'ready')
            (prior / 'status.json').unlink()
            prior.rmdir()

            # Nonzero systemd-run exit on install emits unknown (changed=True), never definite changed=False.
            fake_srun = root / 'fake-systemd-run'
            fake_srun.write_text('#!/bin/sh\nexit 1\n')
            fake_srun.chmod(0o755)
            data, sha = _make_release_archive()
            inst_env = dict(env, OM_EDGE_RUNNER='print(1)\n', OM_EDGE_SYSTEMD_RUN=str(fake_srun))
            cfg_header = json.dumps({'test_hostname': SMOKE, 'test_target': LOCAL_TEST_TARGET}).encode('utf-8') + b'\n'
            inst_done = subprocess.run(
                [sys.executable, '-I', '-c', edge._REMOTE_GATEWAY_SCRIPT, 'install', rel_id2, unit2,
                 '0.1.4', EDGE_RELEASE_COMMIT, sha, '0.1.2', attempt2],
                input=cfg_header + data, capture_output=True, env=inst_env, timeout=15)
            self.assertEqual(inst_done.returncode, 0, inst_done.stderr)
            inst_out = json.loads(inst_done.stdout.decode('utf-8'))
            self.assertEqual((inst_out['state'], inst_out['changed'], inst_out['error_code']),
                             ('unknown', True, 'unit_launch_uncertain'))

    def test_remote_detached_runner_self_undo_ownership_and_no_undo_on_status_write_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            state_dir = root / 'release-state'
            state_dir.mkdir()
            attempt = 'op-111111111111'
            for mode in ('fail_switch', 'succeed', 'status_write_fail', 'foreign_same_release_pending'):
                base = root / f'base-{mode}'
                pkg = base / 'ce-edge-0.1.4'
                (pkg / 'scripts').mkdir(parents=True)
                (base / 'config.json').write_text(json.dumps({'test_hostname': SMOKE, 'test_target': LOCAL_TEST_TARGET}))
                undo_marker = root / f'undo-{mode}.ran'
                if mode == 'foreign_same_release_pending':
                    # Competing attempt of the EXACT same version & commit created pending.json.
                    (pkg / 'scripts' / 'install.py').write_text(
                        f'import json, pathlib, sys; pathlib.Path({str(state_dir / "pending.json")!r}).write_text('
                        f'json.dumps({{"version": "0.1.4", "commit": {EDGE_RELEASE_COMMIT!r}, '
                        f'"package_dir": "/var/lib/ce-edge/releases/0.1.4-aaaaaaaaaaaa-op-999999999999/ce-edge-0.1.4"}})); sys.exit(1)\n')
                else:
                    (pkg / 'scripts' / 'install.py').write_text(
                        f'import json, pathlib; pathlib.Path({str(state_dir / "pending.json")!r}).write_text('
                        f'json.dumps({{"version": "0.1.4", "package_dir": {str(pkg)!r}}}))\n')
                (pkg / 'scripts' / 'check.py').write_text('import sys; sys.exit(0)\n')
                if mode == 'fail_switch':
                    (pkg / 'scripts' / 'switch-on.py').write_text('import sys; sys.exit(1)\n')
                elif mode == 'status_write_fail':
                    # switch-on succeeds, then base becomes read-only so writing final succeeded status fails.
                    (pkg / 'scripts' / 'switch-on.py').write_text(f'import os; os.chmod({str(base)!r}, 0o500)\n')
                else:
                    (pkg / 'scripts' / 'switch-on.py').write_text('import sys; sys.exit(0)\n')
                (pkg / 'scripts' / 'undo.py').write_text(
                    f'import pathlib; pathlib.Path({str(undo_marker)!r}).write_text("1"); '
                    f'pathlib.Path({str(state_dir / "pending.json")!r}).unlink(missing_ok=True); print("After undo: 0.1.2")\n')
                env = {'PATH': '/usr/bin:/bin', 'OM_EDGE_STATE_DIR': str(state_dir), 'OM_EDGE_PYTHON': sys.executable}
                try:
                    done = subprocess.run([sys.executable, '-I', '-c', edge._REMOTE_DETACHED_RUNNER,
                                           str(base), str(pkg), '0.1.2', '0.1.4', EDGE_RELEASE_COMMIT, attempt],
                                          stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env, timeout=15)
                finally:
                    os.chmod(base, 0o700)
                    (state_dir / 'pending.json').unlink(missing_ok=True)
                self.assertEqual(done.returncode, 0, done.stderr)
                st_doc = json.loads((base / 'status.json').read_text('utf-8'))
                if mode == 'fail_switch':
                    self.assertEqual((st_doc['state'], st_doc['stage'], st_doc['after_version'], st_doc['attempt_id']),
                                     ('rolled_back', 'switch_on_failed', '0.1.2', attempt))
                    self.assertTrue(undo_marker.exists())
                elif mode == 'succeed':
                    self.assertEqual((st_doc['state'], st_doc['after_version'], st_doc['attempt_id']), ('succeeded', '0.1.4', attempt))
                    self.assertFalse(undo_marker.exists())
                elif mode == 'status_write_fail':
                    # Bookkeeping write failure after successful switch-on MUST NOT undo!
                    self.assertFalse(undo_marker.exists())
                    self.assertEqual(st_doc['state'], 'running')
                elif mode == 'foreign_same_release_pending':
                    # Competing same-version, same-commit pending.json MUST NOT trigger undo!
                    self.assertFalse(undo_marker.exists())
                    self.assertEqual((st_doc['state'], st_doc['error_code']), ('unknown', 'pending_owner_unclear'))

    def test_remote_undo_script_and_runner_timeout_stays_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            releases, state_dir, cfg_dir = root / 'releases', root / 'release-state', root / 'etc'
            route_lock = root / 'route.lock'
            releases.mkdir(); state_dir.mkdir(); cfg_dir.mkdir()
            route_lock.write_text('')
            fake_sc = root / 'fake-systemctl'
            fake_sc.write_text('#!/bin/sh\necho "LoadState=not-found"\necho "ActiveState=inactive"\nexit 0\n')
            fake_sc.chmod(0o755)
            env = {'PATH': '/usr/bin:/bin', 'OM_EDGE_RELEASES_ROOT': str(releases), 'OM_EDGE_STATE_DIR': str(state_dir),
                   'OM_EDGE_CONFIG_DIR': str(cfg_dir), 'OM_EDGE_ROUTE_LOCK': str(route_lock),
                   'OM_EDGE_SYSTEMCTL': str(fake_sc), 'OM_EDGE_PYTHON': sys.executable}

            # Missing package refused before running undo.py.
            res = self._run_remote(edge._REMOTE_GATEWAY_SCRIPT, ['undo', '_undo_', '_undo_', '0.1.4', EDGE_RELEASE_COMMIT, '0.1.3'], env)
            self.assertEqual((res['ok'], res['code'], res['changed']), (False, 'missing_package', False))

            # Valid release package runs undo.py and reports After undo version.
            rel_dir = releases / f'0.1.4-{EDGE_RELEASE_COMMIT[:12]}-op-111111111111'
            pkg = rel_dir / 'ce-edge-0.1.4'
            (pkg / 'scripts').mkdir(parents=True)
            (pkg / 'VERSION').write_text('0.1.4\n')
            (pkg / 'COMMIT').write_text(EDGE_RELEASE_COMMIT + '\n')
            undo_ran_flag = root / 'remote-undo.ran'
            (pkg / 'scripts' / 'undo.py').write_text(
                f'import pathlib; pathlib.Path({str(undo_ran_flag)!r}).write_text("1"); print("After undo: 0.1.3")\n')
            sums = ''.join(f'{hashlib.sha256((pkg / p).read_bytes()).hexdigest()}  {p}\n'
                           for p in ('COMMIT', 'VERSION', 'scripts/undo.py'))
            (pkg / 'SHA256SUMS').write_text(sums)
            (rel_dir / 'status.json').write_text(json.dumps({'state': 'succeeded'}))

            # Pending marker or rollback.json or active unit without status.json refuses undo with busy (changed=False).
            (state_dir / 'pending.json').write_text('{}')
            res_busy = self._run_remote(edge._REMOTE_GATEWAY_SCRIPT, ['undo', '_undo_', '_undo_', '0.1.4', EDGE_RELEASE_COMMIT, '0.1.3'], env)
            self.assertEqual((res_busy['ok'], res_busy['code'], res_busy['changed']), (False, 'busy', False))
            (state_dir / 'pending.json').unlink()

            (state_dir.parent / 'rollback.json').write_text('{}')
            res_rb = self._run_remote(edge._REMOTE_GATEWAY_SCRIPT, ['undo', '_undo_', '_undo_', '0.1.4', EDGE_RELEASE_COMMIT, '0.1.3'], env)
            self.assertEqual((res_rb['ok'], res_rb['code'], res_rb['changed']), (False, 'busy', False))
            (state_dir.parent / 'rollback.json').unlink()

            nostatus = releases / '0.1.5-bbbbbbbbbbbb-op-222222222222'
            nostatus.mkdir()
            fake_sc.write_text('#!/bin/sh\nif [ "$5" = "ce-edge-release-0.1.5-bbbbbbbbbbbb-op-222222222222.service" ]; then echo "LoadState=loaded"; echo "ActiveState=activating"; else echo "LoadState=not-found"; echo "ActiveState=inactive"; fi\nexit 0\n')
            res_act = self._run_remote(edge._REMOTE_GATEWAY_SCRIPT, ['undo', '_undo_', '_undo_', '0.1.4', EDGE_RELEASE_COMMIT, '0.1.3'], env)
            self.assertEqual((res_act['ok'], res_act['code'], res_act['changed']), (False, 'busy', False))
            nostatus.rmdir()
            fake_sc.write_text('#!/bin/sh\necho "LoadState=not-found"\necho "ActiveState=inactive"\nexit 0\n')

            # Pre-activation stale running status (0.1.4 -> 0.1.5) must NOT be retired when verified.json check fails.
            stale_u = releases / '0.1.5-cccccccccccc-op-444444444444'
            stale_u.mkdir()
            stale_doc = {'schema': 1, 'attempt_id': 'op-444444444444', 'state': 'running', 'stage': 'install',
                         'changed': False, 'before_version': '0.1.4', 'target_version': '0.1.5'}
            (stale_u / 'status.json').write_text(json.dumps(stale_doc))

            # Missing verified.json, wrong earlier version, hand install (missing before.files.VERSION), or wrong commit
            # all refuse with previous_mismatch (changed=False), without starting undo.py or retiring stale status.
            bad_verified = (
                None,
                {'id': ['0.1.4', EDGE_RELEASE_COMMIT], 'before': {'files': {'VERSION': ['file', '0.1.2\n']}}},
                {'id': ['0.1.4', EDGE_RELEASE_COMMIT], 'before': {'files': {}}},
                {'id': ['0.1.4', 'b' * 40], 'before': {'files': {'VERSION': ['file', '0.1.3\n']}}},
            )
            for vdoc in bad_verified:
                vf = state_dir / 'verified.json'
                if vdoc is None:
                    vf.unlink(missing_ok=True)
                else:
                    vf.write_text(json.dumps(vdoc))
                res_bad = self._run_remote(edge._REMOTE_GATEWAY_SCRIPT, ['undo', '_undo_', '_undo_', '0.1.4', EDGE_RELEASE_COMMIT, '0.1.3'], env)
                self.assertEqual((res_bad['ok'], res_bad['code'], res_bad['changed']), (False, 'previous_mismatch', False))
                self.assertFalse(undo_ran_flag.exists())
                self.assertEqual(json.loads((stale_u / 'status.json').read_text('utf-8'))['state'], 'running')

            # Matching verified.json allows undo.py to run, retires stale pre-activation status, and unblocks preflight.
            (state_dir / 'verified.json').write_text(json.dumps({
                'id': ['0.1.4', EDGE_RELEASE_COMMIT], 'before': {'files': {'VERSION': ['file', '0.1.3\n']}}}))
            res_ok = self._run_remote(edge._REMOTE_GATEWAY_SCRIPT, ['undo', '_undo_', '_undo_', '0.1.4', EDGE_RELEASE_COMMIT, '0.1.3'], env)
            self.assertEqual((res_ok['ok'], res_ok['version'], res_ok['changed']), (True, '0.1.3', True))
            self.assertTrue(undo_ran_flag.exists())
            retired_u = json.loads((stale_u / 'status.json').read_text('utf-8'))
            self.assertEqual((retired_u['state'], retired_u['error_code']), ('failed', 'interrupted_pre_activation'))
            rel_next, unit_next = edge._remote_ids('0.1.5', EDGE_RELEASE_COMMIT, 'op-888888888888')
            self.assertEqual(self._run_remote(edge._REMOTE_GATEWAY_SCRIPT, ['preflight', rel_next, unit_next, '0.1.3'], env)['state'], 'ready')
            (stale_u / 'status.json').unlink()
            stale_u.rmdir()

            # Verify SshReleaseTransport.undo_release forwards expected_previous in remote argv.
            seen_ssh = []
            def fake_ssh_run(argv, inp, env_, to):
                seen_ssh.append(argv[-1])
                return subprocess.CompletedProcess(argv, 0, json.dumps({'ok': False, 'code': 'previous_mismatch', 'changed': False}).encode(), b'')
            with patch.object(edge, 'TMP', tmp):
                tx_ssh = edge.SshReleaseTransport(EDGE, dict(EDGE, user='owner_edge'), KEY, KEY, run=fake_ssh_run)
                self.assertEqual(tx_ssh.undo_release('0.1.4', EDGE_RELEASE_COMMIT, '0.1.3')['code'], 'previous_mismatch')
            self.assertIn('0.1.3', seen_ssh[0])

            # Runner timeout (a3.3): check.py times out -> stays unknown WITHOUT calling undo.py.
            base = root / 'base-timeout'
            tpkg = base / 'ce-edge-0.1.4'
            (tpkg / 'scripts').mkdir(parents=True)
            (base / 'config.json').write_text(json.dumps({'test_hostname': SMOKE, 'test_target': LOCAL_TEST_TARGET}))
            undo_ran = root / 'undo-timeout.ran'
            (tpkg / 'scripts' / 'install.py').write_text('import sys; sys.exit(0)\n')
            (tpkg / 'scripts' / 'check.py').write_text('import time; time.sleep(3)\n')
            (tpkg / 'scripts' / 'switch-on.py').write_text('import sys; sys.exit(0)\n')
            (tpkg / 'scripts' / 'undo.py').write_text(f'import pathlib; pathlib.Path({str(undo_ran)!r}).write_text("1")\n')
            run_env = {'PATH': '/usr/bin:/bin', 'OM_EDGE_STATE_DIR': str(state_dir),
                       'OM_EDGE_PYTHON': sys.executable, 'OM_EDGE_SCRIPT_TIMEOUT': '1'}
            done = subprocess.run([sys.executable, '-I', '-c', edge._REMOTE_DETACHED_RUNNER,
                                   str(base), str(tpkg), '0.1.2', '0.1.4', EDGE_RELEASE_COMMIT, 'op-333333333333'],
                                  stdin=subprocess.DEVNULL, capture_output=True, text=True, env=run_env, timeout=15)
            self.assertEqual(done.returncode, 0, done.stderr)
            st_doc = json.loads((base / 'status.json').read_text('utf-8'))
            self.assertEqual((st_doc['state'], st_doc['error_code']), ('unknown', 'step_timeout'))
            self.assertFalse(undo_ran.exists())

            # do_undo timeout (a3.3): undo.py times out -> stays unknown ('undo_timeout') and runs ONCE (no second retry).
            ubase = root / 'base-undo-timeout'
            upkg = ubase / 'ce-edge-0.1.4'
            (upkg / 'scripts').mkdir(parents=True)
            (ubase / 'config.json').write_text(json.dumps({'test_hostname': SMOKE, 'test_target': LOCAL_TEST_TARGET}))
            undo_count = root / 'undo-count.txt'
            (upkg / 'scripts' / 'install.py').write_text('import sys; sys.exit(0)\n')
            (upkg / 'scripts' / 'check.py').write_text('import sys; sys.exit(1)\n')
            (upkg / 'scripts' / 'switch-on.py').write_text('import sys; sys.exit(0)\n')
            (upkg / 'scripts' / 'undo.py').write_text(
                f'import pathlib, time; p = pathlib.Path({str(undo_count)!r}); '
                f'p.write_text(str(int(p.read_text()) + 1 if p.exists() else 1)); time.sleep(3)\n')
            done_u = subprocess.run([sys.executable, '-I', '-c', edge._REMOTE_DETACHED_RUNNER,
                                     str(ubase), str(upkg), '0.1.2', '0.1.4', EDGE_RELEASE_COMMIT, 'op-555555555555'],
                                    stdin=subprocess.DEVNULL, capture_output=True, text=True, env=run_env, timeout=15)
            self.assertEqual(done_u.returncode, 0, done_u.stderr)
            ust_doc = json.loads((ubase / 'status.json').read_text('utf-8'))
            self.assertEqual((ust_doc['state'], ust_doc['error_code']), ('unknown', 'undo_timeout'))
            self.assertEqual(undo_count.read_text().strip(), '1')

            # Unchecked write_status(running, check, True) failure (a1.2): exits without running check.py or undo.py.
            wbase = root / 'base-wfail'
            wpkg = wbase / 'ce-edge-0.1.4'
            (wpkg / 'scripts').mkdir(parents=True)
            (wbase / 'config.json').write_text(json.dumps({'test_hostname': SMOKE, 'test_target': LOCAL_TEST_TARGET}))
            chk_ran = root / 'chk-wfail.ran'
            (wpkg / 'scripts' / 'install.py').write_text(f'import os; os.chmod({str(wbase)!r}, 0o500)\n')
            (wpkg / 'scripts' / 'check.py').write_text(f'import pathlib; pathlib.Path({str(chk_ran)!r}).write_text("1")\n')
            (wpkg / 'scripts' / 'switch-on.py').write_text('import sys; sys.exit(0)\n')
            (wpkg / 'scripts' / 'undo.py').write_text('import sys; sys.exit(0)\n')
            try:
                done_w = subprocess.run([sys.executable, '-I', '-c', edge._REMOTE_DETACHED_RUNNER,
                                         str(wbase), str(wpkg), '0.1.2', '0.1.4', EDGE_RELEASE_COMMIT, 'op-666666666666'],
                                        stdin=subprocess.DEVNULL, capture_output=True, text=True, env=run_env, timeout=15)
            finally:
                os.chmod(wbase, 0o700)
            self.assertEqual(done_w.returncode, 1)
            self.assertFalse(chk_ran.exists())

            # write_status(running, undo, True) failure before do_undo(install_failed) (a2.2): exits 1 without calling undo.py.
            ubase2 = root / 'base-wfail-undo'
            upkg2 = ubase2 / 'ce-edge-0.1.4'
            (upkg2 / 'scripts').mkdir(parents=True)
            (ubase2 / 'config.json').write_text(json.dumps({'test_hostname': SMOKE, 'test_target': LOCAL_TEST_TARGET}))
            undo_ran2 = root / 'undo-wfail.ran'
            (upkg2 / 'scripts' / 'install.py').write_text(
                f'import json, os, pathlib, sys; pathlib.Path({str(state_dir / "pending.json")!r}).write_text('
                f'json.dumps({{"package_dir": {str(upkg2)!r}}})); os.chmod({str(ubase2)!r}, 0o500); sys.exit(1)\n')
            (upkg2 / 'scripts' / 'check.py').write_text('import sys; sys.exit(0)\n')
            (upkg2 / 'scripts' / 'switch-on.py').write_text('import sys; sys.exit(0)\n')
            (upkg2 / 'scripts' / 'undo.py').write_text(f'import pathlib; pathlib.Path({str(undo_ran2)!r}).write_text("1")\n')
            try:
                done_wu = subprocess.run([sys.executable, '-I', '-c', edge._REMOTE_DETACHED_RUNNER,
                                          str(ubase2), str(upkg2), '0.1.2', '0.1.4', EDGE_RELEASE_COMMIT, 'op-777777777777'],
                                         stdin=subprocess.DEVNULL, capture_output=True, text=True, env=run_env, timeout=15)
            finally:
                os.chmod(ubase2, 0o700)
                (state_dir / 'pending.json').unlink(missing_ok=True)
            self.assertEqual(done_wu.returncode, 1)
            self.assertFalse(undo_ran2.exists())


class EdgeReleaseEndToEndCardFlowTests(test_confirm_cards.CardCase):
    def setUp(self):
        super().setUp()
        self.now = time.time()
        self.admin.wall = lambda: self.now
        self.policy_path = self.tmp / 'admin-policy.json'
        self._write_policy({'schema_version': 1, 'owner': {'login': 'j3w1', 'github_id': 4242},
                            'edge': EDGE, 'edge_release': EDGE_RELEASE_POLICY})
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(adm, 'POLICY', self.policy_path))
        stack.enter_context(patch.object(c, 'config', return_value={'repos': REGISTERED}))
        stack.enter_context(patch.object(edge, 'local_ipv4_addresses', return_value={LOCAL_TEST_IP}))

    def _write_policy(self, doc):
        self.policy_path.write_text(json.dumps(doc))
        self.admin.ctx['policy'] = adm.validate_policy(doc, REGISTERED)

    def _rel_args(self, sha):
        return {'tag': 'v0.1.4', 'commit': EDGE_RELEASE_COMMIT, 'archive_sha256': sha,
                'test_hostname': SMOKE, 'test_target': LOCAL_TEST_TARGET}

    def test_missing_edge_release_policy_refuses_cleanly_and_older_policy_stays_valid(self):
        old_doc = {'schema_version': 1, 'owner': {'login': 'j3w1', 'github_id': 4242}, 'edge': EDGE}
        self._write_policy(old_doc)
        self.assertIsNone(self.admin.ctx['policy']['edge_release'])
        self.assertEqual(self.admin.plan(caps.get('edge.health'), {})['facts']['edge'], EDGE)
        with self.assertRaises(adm.Refusal) as err:
            self.admin.plan(caps.get('edge.release.install'), self._rel_args('d' * 64))
        self.assertEqual(err.exception.code, 'edge_release_not_configured')

    def test_end_to_end_owner_tap_card_rendering_delivery_step_and_readback(self):
        data, sha = _make_release_archive()
        rel_args = self._rel_args(sha)

        recorded_argvs = []
        def runner(argv, timeout=None):
            recorded_argvs.append(argv)
            if any('om-edge-verify-' in a for a in argv):
                return 0, data, b''
            return 0, b'', b''
        self.admin.runner = runner

        # Proposal, tap, AND immediate admission all run with empty host addresses (PrivateNetwork=yes).
        with patch.object(edge, 'local_ipv4_addresses', return_value=set()):
            # Reason containing test_hostname or test_target is refused before card creation.
            for leaky in (f'Test on {SMOKE}', f'Target {LOCAL_TEST_TARGET}', f'IP {LOCAL_TEST_IP}'):
                with self.assertRaises(adm.Refusal):
                    self.propose('edge.release.install', rel_args, reason=leaky, client_ref='edge-rel-leak')
            proposed = self.propose('edge.release.install', rel_args, reason='Install verified ce-edge v0.1.4.', client_ref='edge-rel-1')
            row = self.requests.get(proposed['card'])
            rendered = decisions.confirm_text(row['decision'])
            self.assertIn('v0.1.4', rendered)
            self.assertIn(EDGE_RELEASE_COMMIT, rendered)
            self.assertIn(sha, rendered)
            self.assertIn('rolls back automatically', rendered)
            self.assertNotIn(SMOKE, rendered)
            self.assertNotIn(LOCAL_TEST_TARGET, rendered)
            self.assertNotIn('/var/lib/om/', rendered)
            self.assertNotIn('decision.args', rendered)
            tapped = self.tap(self.shown(row['id']))
            self.assertTrue(decisions.authentic(tapped))
            op_id = self.admin.admit_card(row['id'])

        op = self.store.read(op_id)
        self.assertEqual(op['state'], 'planned')
        self.assertTrue(op.get('reserved'))
        self.assertIsInstance(op.get('launch_handoff'), dict)
        self.assertTrue(any('--launch' in a for a in recorded_argvs))

        # Detached host-network launcher now sees host interfaces, verifies archive, stages edge-archive and launches govx.
        self.admin.run_launch(op_id, generation=op['reservation_generation'])
        op = self.store.read(op_id)
        self.assertEqual(op['state'], 'running')
        govx_argv = next(a for a in recorded_argvs if any('om-govx-' in x for x in a))
        self.assertIn('--property=IPAddressDeny=any', govx_argv)
        self.assertIn('--property=IPAddressAllow=198.51.100.48', govx_argv)
        self.assertIn('--property=LoadCredential=gateway-owner-key:' + str(adm.CREDENTIAL_SOCKET), govx_argv)
        self.assertIn('--property=LoadCredential=gateway-key:' + str(adm.CREDENTIAL_SOCKET), govx_argv)
        self.assertIn('--property=LoadCredential=edge-archive:' + str(adm.CREDENTIAL_SOCKET), govx_argv)

        # Real credential delivery of both 'step' and 'edge-archive'.
        unit = op['steps'][-1]['unit']
        delivered_step = json.loads(cred.deliver(unit, 'step', store=self.store).decode('utf-8'))
        with patch.object(cred, 'STAGED_OWNER', os.geteuid()):
            delivered_archive = cred.deliver(unit, 'edge-archive', store=self.store)
        self.assertEqual(delivered_archive, data)

        # Real edge_release_step with delivered step + archive.
        fake_tx = _FakeReleaseTransport(healths=[{'version': '0.1.2'}, {'version': '0.1.4'}],
                                        install_reply={'state': 'succeeded', 'changed': True, 'stage': 'done'})
        intent = {'dispatched': False}
        tok = ex.DISPATCH.set(intent)
        try:
            res = edge.edge_release_step(delivered_step, KEY,
                                         read_credential=lambda name: delivered_archive if name == 'edge-archive' else KEY,
                                         transport=fake_tx)
        finally:
            ex.DISPATCH.reset(tok)
        self.assertTrue(intent['dispatched'])
        self.assertEqual(res['native']['version'], '0.1.4')
        self.assertEqual(fake_tx.calls[1], ('preflight', '0.1.4', EDGE_RELEASE_COMMIT, op_id, '0.1.2'))

        # Real readback_step with delivered op_view: stale attempt_id stays unknown, matching attempt_id reconciles.
        def mark_unknown(o):
            o['state'] = 'unknown'
            o['steps'][-1]['state'] = 'unknown'
        self.store.update(op['id'], mark_unknown)
        unknown_op = self.store.read(op['id'])
        self.admin.launch_step(unknown_op, caps.get('edge.release.install'), kind='readback')
        rb_unit = self.store.read(op['id'])['steps'][-1]['unit']
        rb_step = json.loads(cred.deliver(rb_unit, 'step', store=self.store).decode('utf-8'))
        stale_tx = _FakeReleaseTransport(
            healths=[{'version': '0.1.4'}],
            status_reply={'schema': 1, 'attempt_id': 'op-999999999999', 'commit': EDGE_RELEASE_COMMIT,
                          'state': 'succeeded', 'before_version': '0.1.2', 'target_version': '0.1.4'})
        with patch.object(edge, 'SshReleaseTransport', return_value=stale_tx):
            self.assertIsNone(ex.run_step(rb_step, read_credential=lambda name: KEY)['native']['outcome'])
        rb_tx = _FakeReleaseTransport(
            healths=[{'version': '0.1.4'}],
            status_reply={'schema': 1, 'attempt_id': op['id'], 'commit': EDGE_RELEASE_COMMIT,
                          'state': 'succeeded', 'before_version': '0.1.2', 'target_version': '0.1.4'})
        with patch.object(edge, 'SshReleaseTransport', return_value=rb_tx):
            rb_res = ex.run_step(rb_step, read_credential=lambda name: KEY)
        self.assertEqual(rb_res['native']['outcome'], 'succeeded')

        # Host-network launcher refuses a non-local test_target before starting Step 1 or Step 2.
        bad_args = dict(rel_args, test_target='198.51.100.99:18080')
        bad_row = self.tap(self.shown(self.propose('edge.release.install', bad_args, reason='Bad target test.', client_ref='edge-rel-badip')['card']))
        self.store.update(op['id'], lambda o: o.__setitem__('state', 'succeeded'))
        bad_op_id = self.admin.admit_card(bad_row['id'])
        bad_op = self.store.read(bad_op_id)
        self.admin.run_launch(bad_op_id, generation=bad_op['reservation_generation'])
        bad_op = self.store.read(bad_op_id)
        self.assertEqual(bad_op['state'], 'failed')
        self.assertIn('test_target:', bad_op['verdict'])

    def test_card_binding_rejects_mismatched_args_and_expired_tap_and_admin_resolve_lifts_block(self):
        data, sha = _make_release_archive()
        rel_args = self._rel_args(sha)
        row = self.tap(self.shown(self.propose('edge.release.install', rel_args, reason='Install v0.1.4.', client_ref='edge-rel-2')['card']))
        self.admin.runner = lambda argv, timeout=None: (0, data, b'') if any('om-edge-verify-' in a for a in argv) else (0, b'', b'')
        op_id = self.admin.admit_card(row['id'])
        op = self.store.read(op_id)
        self.admin.run_launch(op_id, generation=op['reservation_generation'])
        op = self.store.read(op_id)
        cap = caps.get('edge.release.install')

        # Mutated args refused by effect_binding.
        bad_op = json.loads(json.dumps(op))
        bad_op['args']['archive_sha256'] = 'e' * 64
        with self.assertRaises(adm.Refusal) as err:
            self.admin.effect_binding(bad_op, cap)
        self.assertEqual(err.exception.code, 'card_changed')

        # Expired tap before first step starts refused by effect_binding.
        self.now += decisions.CONFIRM_TAP_SECONDS + 10
        with self.assertRaises(adm.Refusal) as err:
            self.admin.effect_binding(dict(op, steps=[]), cap)
        self.assertEqual(err.exception.code, 'card_stale')
        self.now = time.time()

        # Mark op unknown (blocking edge:nginx lock), then lift via admin.resolve card and admit next install cleanly.
        def mark_unknown(o):
            o['state'] = 'unknown'
            o['steps'][-1]['state'] = 'unknown'
        self.store.update(op['id'], mark_unknown)

        res_card = self.tap(self.shown(self.propose(
            'admin.resolve', {'op': op['id'], 'outcome': 'failed', 'evidence': 'Verified manual undo on gateway; version 0.1.2.'},
            reason='Lift blocked unknown gateway release install after manual recovery.', client_ref='resolve-edge-1')['card']))
        resolved_id = self.admin.admit_card(res_card['id'])
        self.assertEqual(resolved_id, op['id'])
        self.assertEqual(self.store.read(op['id'])['state'], 'failed')

        # Next install now admits and launches cleanly (not waiting on the cleared lock).
        row2 = self.tap(self.shown(self.propose('edge.release.install', rel_args, reason='Retry v0.1.4 after recovery.', client_ref='edge-rel-3')['card']))
        op_id2 = self.admin.admit_card(row2['id'])
        op2 = self.store.read(op_id2)
        self.assertNotIn('waiting_on', op2)
        self.admin.run_launch(op_id2, generation=op2['reservation_generation'])
        op2 = self.store.read(op_id2)
        self.assertEqual(op2['state'], 'running')
        self.assertNotIn('waiting_on', op2)

    def test_edge_release_undo_end_to_end_card_version_mismatch_and_readback(self):
        undo_args = {'tag': 'v0.1.4', 'commit': EDGE_RELEASE_COMMIT, 'expected_previous': '0.1.3'}
        proposed = self.propose('edge.release.undo', undo_args, reason='Roll back faulty gateway release v0.1.4.', client_ref='edge-undo-1')
        row = self.requests.get(proposed['card'])
        rendered = decisions.confirm_text(row['decision'])
        self.assertIn('0.1.4', rendered)
        self.assertIn('0.1.3', rendered)
        self.assertIn('Refuses with no change', rendered)
        self.assertNotIn('/var/lib/om/', rendered)
        self.assertNotIn('decision.args', rendered)

        tapped = self.tap(self.shown(row['id']))
        recorded = []
        self.admin.runner = lambda argv, timeout=None: (recorded.append(argv) or (0, b'', b''))
        op_id = self.admin.admit_card(tapped['id'])
        op = self.store.read(op_id)
        self.assertEqual(op['state'], 'running')
        govx_argv = next(a for a in recorded if any('om-govx-' in x for x in a))
        self.assertIn('--property=IPAddressDeny=any', govx_argv)
        self.assertIn('--property=IPAddressAllow=198.51.100.48', govx_argv)
        self.assertIn('--property=LoadCredential=gateway-owner-key:' + str(adm.CREDENTIAL_SOCKET), govx_argv)
        self.assertIn('--property=LoadCredential=gateway-key:' + str(adm.CREDENTIAL_SOCKET), govx_argv)
        self.assertFalse(any('edge-archive' in a for a in govx_argv))

        unit = op['steps'][-1]['unit']
        delivered_step = json.loads(cred.deliver(unit, 'step', store=self.store).decode('utf-8'))

        # Live version mismatch refuses with no change and never invokes undo_release.
        tx_wrong = _FakeReleaseTransport(healths=[{'version': '0.1.5'}])
        with self.assertRaises(ex.StepError) as err:
            edge.edge_release_undo_step(delivered_step, KEY, read_credential=lambda name: KEY, transport=tx_wrong)
        self.assertEqual((err.exception.code, err.exception.definite), ('version', True))
        self.assertEqual(tx_wrong.calls, ['health'])

        # Matching live version runs undo_release and verifies edge.health returns expected_previous.
        tx_ok = _FakeReleaseTransport(healths=[{'version': '0.1.4'}, {'version': '0.1.3'}],
                                      undo_reply={'ok': True, 'version': '0.1.3', 'code': None, 'changed': True})
        intent = {'dispatched': False}
        tok = ex.DISPATCH.set(intent)
        try:
            res = edge.edge_release_undo_step(delivered_step, KEY, read_credential=lambda name: KEY, transport=tx_ok)
        finally:
            ex.DISPATCH.reset(tok)
        self.assertTrue(intent['dispatched'])
        self.assertEqual(res['native']['version'], '0.1.3')

        # Real readback_step for edge.release.undo: unknown undo stays unknown (None) for manual check & admin.resolve.
        def mark_unknown(o):
            o['state'] = 'unknown'
            o['steps'][-1]['state'] = 'unknown'
        self.store.update(op_id, mark_unknown)
        self.admin.launch_step(self.store.read(op_id), caps.get('edge.release.undo'), kind='readback')
        rb_unit = self.store.read(op_id)['steps'][-1]['unit']
        rb_step = json.loads(cred.deliver(rb_unit, 'step', store=self.store).decode('utf-8'))
        rb_tx = _FakeReleaseTransport(healths=[{'version': '0.1.3'}])
        with patch.object(edge, 'SshReleaseTransport', return_value=rb_tx):
            self.assertIsNone(ex.run_step(rb_step, read_credential=lambda name: KEY)['native']['outcome'])

    def test_pre_activation_restart_recovery_and_post_change_stays_unknown(self):
        _, sha = _make_release_archive()
        plan = self.admin.plan(caps.get('edge.release.install'), self._rel_args(sha))
        op_view = {'id': 'op-444444444444', 'plan': plan}
        base_st = {'schema': 1, 'attempt_id': 'op-444444444444', 'commit': EDGE_RELEASE_COMMIT,
                   'state': 'interrupted', 'before_version': '0.1.2', 'target_version': '0.1.4'}

        # Provably pre-activation (unit stopped -> interrupted, changed=False, no pending.json, live == before_version) -> 'failed'.
        tx_clean = _FakeReleaseTransport(healths=[{'version': '0.1.2'}],
                                         status_reply=dict(base_st, changed=False, pending_exists=False))
        self.assertEqual(edge.readback_edge_release(op_view, transport=tx_clean), 'failed')

        # Post-change (changed=True), pending.json present, or live version mismatch MUST stay unknown (None), no auto-undo.
        for st_extra, live in (({'changed': True, 'pending_exists': False}, '0.1.2'),
                               ({'changed': False, 'pending_exists': True}, '0.1.2'),
                               ({'changed': False, 'pending_exists': False}, '0.1.4')):
            tx = _FakeReleaseTransport(healths=[{'version': live}], status_reply=dict(base_st, **st_extra))
            self.assertIsNone(edge.readback_edge_release(op_view, transport=tx))


if __name__ == '__main__':
    unittest.main()
