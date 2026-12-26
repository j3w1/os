"""OM Browser's private-host certificate exceptions (kit/lib/ce_browser_ctl/certs.py, PES #149 R12 c), mocked: the
scripted site and fake vault of test_browser_login, with a fake Chromium for certificate interstitials (page.certificate,
page.cert_proceed, Page.reload, Target.closeTarget) and a vault that keeps a ledger of exceptions and the broker's
policy window (pm.cert, pm.cert_check, pm.cert_window). Nothing reaches this machine's browser, vault or policy folder.

What must hold: the controller applies a decision only after the ledger allows it (pm.cert_check), opens the window for
that one host, reloads until Chromium lets the interstitial proceed, proceeds only for the same host and leaf, and closes
the window on every path; a document that loads with a certificate error the ledger does not hold (revoked, public,
unknown) closes its tab and writes nothing; agents get no tool that could click through while a warning shows;
browser_cert_accept records the exception for the one account whose origins hold a private host, never a public one;
and a login on a page loaded through an exception needs a private address, as plain http does. Hosts are private
examples and certificates synthetic digests; no value appears in any answer, event or journal line.
"""
import asyncio
import json
import os
import pathlib
import tempfile
import threading
import time
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import support  # noqa: F401  (kit/lib on the path; owner guard)

import ce_pm_api
import ce_browser_instances as instances
import ce_secrets as s
from ce_browser_ctl import Config, certs, desktop, facade, login, policy, tools
from ce_browser_ctl.control import Refused
from ce_browser_ctl.engine import EngineError, EngineUnavailable
from test_browser_login import (Case, FakeVault, PASSWORD, World, field, correct, run)
from test_browser_controller import FakeDesktop
import test_browser_controller as controller_tests
from ce_browser_ctl import server

LAN = '192.168.99.20'
NAS = 'nas.lan'
LEAF = 'a' * 64
OTHER_LEAF = 'b' * 64
ERROR = 'net::ERR_CERT_AUTHORITY_INVALID'
LAN_HTTPS = 'https://192.168.99.20'
PROD = 'password-manager'


class CertClock:
    """Only certs.py sees this asyncio proxy; engine I/O and the test deadline use real time."""
    def __init__(self):
        self.now = 100.0

    def time(self):
        return self.now

    def get_running_loop(self):
        return self

    async def sleep(self, seconds):
        self.now += seconds
        await asyncio.sleep(0)

    def __getattr__(self, name):
        return getattr(asyncio, name)


class CertWorld(World):
    async def until(self, cond, timeout=10.0):
        deadline = time.monotonic() + timeout
        while not cond():
            if time.monotonic() > deadline:
                raise AssertionError('timed out waiting')
            await asyncio.sleep(0.001)


class CertVault(FakeVault):
    """The fake vault plus a ledger per account and the broker's policy window, with ce_pm_api's caller matrix."""

    def __init__(self, base: FakeVault):
        super().__init__()
        self.accounts = base.accounts
        self.ledger = {}               # account id -> {(host, sha256): {error, accepted_by}}
        self.window = None             # the host the window names now
        self.windows = []              # (state, host) in order
        self.permit = None
        self.used = False
        self.window_lock = threading.Lock()

    def holds(self, host, sha256):
        return any((host, sha256) in pairs for pairs in self.ledger.values())

    def call(self, request):
        op = request['operation']
        if op not in ('pm.cert', 'pm.cert_check', 'pm.cert_window'):
            return super().call(request)
        if op == 'pm.cert_window' and request.get('state') == 'reset':
            self.check(request)
            with self.window_lock:
                self.permit = self.window = None
            return {'state': 'reset'}
        self.calls.append(dict(request))
        fail = self.fail.get(op + ':' + str(request.get('action') or request.get('state'))) or self.fail.get(op)
        if fail:
            fail = fail(request) if callable(fail) else fail
            if fail:
                raise s.Coded(fail) if fail in s.CODES else ConnectionResetError(fail)
        self.check(request)
        if op == 'pm.cert_check':
            return {'accepted': self.holds(request['host'], request['sha256'])}
        if op == 'pm.cert_window':
            with self.window_lock:
                state = request['state']
                if state == 'reset':
                    self.permit = self.window = None
                    return {'state': state}
                if state == 'prepare':
                    self.permit = uuid.uuid4().hex
                    self.used = False
                    self.window = None
                    return {'state': state, 'permit': self.permit}
                if request.get('permit') != self.permit or self.permit is None or state == 'open' and self.used:
                    raise s.Coded('refused')
                if state == 'open':
                    if not self.holds(request['host'], request['sha256']):
                        raise s.Coded('refused')
                    self.used = True
                    self.window = request['host']
                else:
                    self.permit = self.window = None
                self.windows.append((state, request['host']))
                return {'state': state, 'host': request['host'], 'sha256': request['sha256']}
        account = next((a for (alias, _), a in self.accounts.items()
                        if alias == request['alias'] and a['record']['id'] == request['account']), None)
        if account is None:
            raise s.Coded('absent')
        pairs = self.ledger.setdefault(account['record']['id'], {})
        if request['action'] == 'accept':
            if (request['host'], request['sha256']) in pairs:
                raise s.Coded('exists')
            pairs[(request['host'], request['sha256'])] = {'error': request.get('error'), 'on_behalf': request['on_behalf'],
                                                           'label': request.get('label')}
            return {'action': 'accept', 'account_id': account['record']['id'], 'host': request['host']}
        removed = [k for k in pairs if k[0] == request['host']]
        for k in removed:
            del pairs[k]
        return {'action': 'revoke', 'removed': len(removed)}


class Chromium:
    """Certificate interstitials as Chromium shows them: per tab its host, leaf and error; it may proceed only while the
    vault's window names the host and the tab was reloaded `reloads_needed` times since (the policy reload)."""

    def __init__(self, world):
        self.w, self.site = world, world.site
        self.tabs = {}
        self.closed, self.reloads, self.proceeded, self.calls = [], [], [], []
        self.site.hooks.update({'page.certificate': self.certificate, 'page.cert_proceed': self.proceed,
                                'cdp.send': self.cdp})

    def show(self, target, host=LAN, leaf=LEAF, error=ERROR, reloads_needed=2, announce=True):
        self.tabs[target] = {'host': host, 'leaf': leaf, 'error': error, 'need': reloads_needed, 'since': None,
                             'loader': 'L-ERR-' + target, 'interstitial': True}
        if announce:
            self.site.on_event('event.navigation', {'target_id': target, 'frame_id': target,
                                                    'url': 'chrome-error://chromewebdata/', 'loader_id': 'L-ERR-' + target})
            self.site.on_event('event.certificate', {'state': 'interstitial', 'target_id': target, 'frame_id': target,
                                                     'main_frame': True, 'loader_id': 'L-ERR-' + target, 'host': host,
                                                     'error': error, 'leaf_sha256': leaf})

    def overridable(self, t):
        return self.w.vault.window == t['host'] and t['since'] is not None and t['since'] >= t['need']

    def certificate(self, params):
        self.calls.append(('page.certificate', params['target_id']))
        t = self.tabs.get(params['target_id'])
        if t is None:
            return {'target_id': params['target_id'], 'loader_id': 'L', 'interstitial': False, 'host': None,
                    'error': None, 'leaf_sha256': None, 'chain_length': 0, 'overridable': None}
        return {'target_id': params['target_id'], 'loader_id': t['loader'], 'interstitial': t['interstitial'],
                'host': t['host'], 'error': t['error'] if t['interstitial'] else None, 'leaf_sha256': t['leaf'],
                'chain_length': 2, 'overridable': self.overridable(t) if t['interstitial'] else None}

    def proceed(self, params):
        self.calls.append(('page.cert_proceed', params['target_id']))
        t = self.tabs.get(params['target_id'])

        def refuse(code):
            raise EngineError(-32001, code, {'refusal': code})
        if t is None or not t['interstitial']:
            refuse('not_interstitial')
        if t['host'] != params['host']:
            refuse('host_changed')
        if t['leaf'] != params['sha256']:
            refuse('certificate_changed')
        if not self.overridable(t):
            refuse('not_overridable')
        t['interstitial'] = False
        self.proceeded.append((params['target_id'], params['host'], params['sha256']))
        url = 'https://' + t['host'] + '/'
        self.site.on_event('event.navigation', {'target_id': params['target_id'], 'frame_id': params['target_id'],
                                                'url': url, 'loader_id': 'L-OK-' + params['target_id']})
        # The page loads with its certificate error (Chromium now remembers the decision): the guard checks it.
        self.site.on_event('event.certificate', {'state': 'loaded', 'target_id': params['target_id'],
                                                 'frame_id': params['target_id'], 'main_frame': True,
                                                 'loader_id': 'L-OK-' + params['target_id'], 'host': t['host'],
                                                 'error': None, 'leaf_sha256': t['leaf'], 'remote_address': LAN})
        return {'proceeded': True, 'host': t['host'], 'sha256': t['leaf'], 'loader_id': t['loader']}

    def cdp(self, params):
        if params.get('method') == 'Page.reload':
            self.reloads.append(params['target'])
            t = self.tabs.get(params['target'])
            if t is not None and self.w.vault.window == t['host']:
                t['since'] = (t['since'] or 0) + 1
            return {'result': {}}
        if params.get('method') == 'Target.closeTarget':
            target = params['params']['targetId']
            self.closed.append(target)
            self.tabs.pop(target, None)
            self.site.on_event('event.target', {'change': 'destroyed', 'target_id': target})
            return {'result': {'success': True}}
        return None


class CertCase(Case):
    def setUp(self):
        super().setUp()
        for name, value in (('POLICY_WAIT', 0.0), ('RELOAD_WAIT', 0.0)):
            self.enterContext(patch.object(certs, name, value))

    def world(self, body, tabs=None, accounts=((PROD, '/lan/nas/admin/', (LAN_HTTPS, 'http://192.168.99.20')),)):
        async def go():
            w = CertWorld(tabs or {'T1': 'login', 'T2': 'login'})
            w.vault = CertVault(w.vault)
            for alias, path, origins in accounts:
                w.vault.add(path, origins, alias=alias, label='NAS ' + path)
            await w.start()
            w.chromium = Chromium(w)
            try:
                await body(w)
            finally:
                await w.stop()
        # Controller startup and control changes clear the clipboard through Desktop. Keep that
        # port on the same explicit fake used by the browser controller tests.
        with patch.object(server, 'Desktop', side_effect=lambda cfg: FakeDesktop()):
            run(go())

    @staticmethod
    async def certificates_settled(w):
        # A broker call being recorded is earlier than its async result. Wait for every certificate
        # consumer to finish, including guards spawned by a successful flow, before asserting no effect.
        await w.until(lambda: not any(task.get_coro().__qualname__.startswith('Certs.')
                                      for task in w.ctl._tasks))

    @staticmethod
    def accept(w, host=LAN, leaf=LEAF, path='/lan/nas/admin/', alias=PROD):
        account = w.vault.held(path, alias)
        w.vault.ledger.setdefault(account['record']['id'], {})[(host, leaf)] = {'error': ERROR}

    @staticmethod
    def broker_ops(w):
        return [(c['operation'], c.get('state') or c.get('action')) for c in w.vault.calls
                if c['operation'].startswith('pm.cert') and c.get('state') != 'reset']

    @staticmethod
    def nothing_written(test, w):
        test.assertFalse([c for c in w.vault.calls if c['operation'] in ('pm.cert', 'pm.write')], 'nothing is written')


class InstanceCertificateTests(unittest.IsolatedAsyncioTestCase):
    """Mocked instance binding, including the helper the coordinator wires into the owner's facade (A5)."""

    def subject(self, instance):
        ctl = SimpleNamespace(config=Config.for_instance(instance),
                              broker=SimpleNamespace(call=AsyncMock(return_value={'state': 'reset'})),
                              engine=SimpleNamespace(generation=1, call=AsyncMock(return_value={'targets': []})),
                              control=SimpleNamespace(events=Mock(), lease=None), spawn_task=Mock(),
                              journal=Mock(), log=Mock())
        reader = Mock(return_value=([], 0.0))
        subject = certs.Certs(ctl, window_reader=reader)
        return subject, ctl, reader

    async def test_only_main_recovers_the_policy_file_and_resets_the_broker_fence(self):
        for instance in instances.INSTANCES.values():
            with self.subTest(instance=instance.name):
                subject, ctl, reader = self.subject(instance)
                self.assertEqual(subject.fence_ready, not instance.cert_window)
                self.assertEqual(subject.recovering, instance.cert_window)
                self.assertTrue(subject.blocked(), 'the reconnect scan still holds input')
                await subject.rescan()
                self.assertFalse(subject.blocked())
                self.assertTrue(await subject.reconcile_window())
                subject.status()
                subject.reset()
                self.assertTrue(subject.blocked(), 'an engine reconnect needs another scan')
                await subject.rescan()
                self.assertFalse(subject.blocked())
                self.assertGreater(reader.call_count, 0)
                ctl.broker.call.assert_awaited_once_with({'operation': 'pm.cert_window', 'state': 'reset'},
                                                        on_behalf='controller')

    async def test_main_keeps_certificate_guard_closures_and_agent_notices(self):
        for instance in instances.INSTANCES.values():
            for accepted in (False, True):
                with self.subTest(instance=instance.name, accepted=accepted):
                    subject, ctl, _ = self.subject(instance)
                    session = SimpleNamespace(id='fixture-agent', principal=SimpleNamespace(kind='orca_agent'))
                    ctl.control.lease = SimpleNamespace(session=session)
                    ctl.broker.call.return_value = {'accepted': accepted}
                    await subject.guard({'target_id': 'T1', 'host': LAN, 'leaf_sha256': LEAF,
                                         'remote_address': LAN, 'main_frame': True})
                    if accepted:
                        ctl.engine.call.assert_not_awaited()
                        self.assertFalse(subject.notices)
                    else:
                        ctl.engine.call.assert_awaited_once_with('cdp.send', {'target': 'browser',
                            'method': 'Target.closeTarget', 'params': {'targetId': 'T1'}}, timeout=certs.LOOK_TIMEOUT)
                        with self.assertRaises(Refused) as caught:
                            subject.take_notice(session)
                        self.assertEqual(caught.exception.code, 'certificate_guard')
                        subject.take_notice(session)  # one notice only
                    self.assertEqual(ctl.broker.call.await_args.args[0]['operation'], 'pm.cert_check')


class PolicyWindowFileTests(unittest.TestCase):
    def test_the_broker_resource_bounds_remain_in_place(self):
        from support import ROOT
        unit = (ROOT / 'kit/templates/ce-secrets-broker@.service').read_text()
        self.assertIn('RuntimeMaxSec=90\n', unit)
        self.assertIn('MemoryMax=128M\n', unit)
        self.assertIn('TasksMax=4\n', unit)

    def test_only_a_safe_complete_regular_window_is_a_known_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = pathlib.Path(tmp)
            path = folder / 'window.json'
            uid = os.geteuid()
            def write(data):
                path.write_text(json.dumps(data))
                path.chmod(0o644)
            def read():
                return certs.read_window(path, trusted_uid=uid)
            with self.assertRaises(OSError):
                read()                         # missing is unknown, even though the broker treats absence as closed
            for hosts in ([], [NAS], ['[fd00::5]']):
                write({ce_pm_api.CERT_WINDOW_KEY: hosts})
                self.assertEqual(read()[0], hosts)
            with self.assertRaises(ValueError):
                certs.read_window(path, trusted_uid=uid + 1)
            for data in ({}, {ce_pm_api.CERT_WINDOW_KEY: None}, {ce_pm_api.CERT_WINDOW_KEY: [NAS, NAS]},
                         {ce_pm_api.CERT_WINDOW_KEY: ['example.test']}, {ce_pm_api.CERT_WINDOW_KEY: [], 'extra': True}):
                write(data)
                with self.assertRaises(ValueError):
                    read()
            write({ce_pm_api.CERT_WINDOW_KEY: []})
            for mode in (0o666, 0o600):
                path.chmod(mode)
                with self.assertRaises(ValueError):
                    read()
            path.chmod(0o644)
            folder.chmod(0o777)
            with self.assertRaises(ValueError):
                read()
            folder.chmod(0o700)
            link = folder / 'other'
            os.link(path, link)
            with self.assertRaises(ValueError):
                read()
            link.unlink()
            path.unlink()
            path.symlink_to('other')
            with self.assertRaises(OSError):
                read()
            path.unlink()
            path.write_bytes(b'{' + b' ' * 4096)
            path.chmod(0o644)
            with self.assertRaises(ValueError):
                read()


# ======================================================================================================
# The flow: only after the ledger allows it; re-check before proceeding; the window closed on every path
# ======================================================================================================

class FlowTests(CertCase):
    def test_an_interstitial_the_ledger_holds_is_applied_by_itself_and_the_window_closes(self):
        async def body(w):
            self.accept(w)
            w.chromium.show('T1')
            await w.until(lambda: w.chromium.proceeded)
            await w.until(lambda: w.vault.windows[-1:] == [('close', LAN)])
            await self.certificates_settled(w)
            self.assertEqual(w.chromium.proceeded, [('T1', LAN, LEAF)])
            ops = self.broker_ops(w)
            self.assertEqual(ops[:4], [('pm.cert_check', None), ('pm.cert_check', None),
                                      ('pm.cert_window', 'prepare'), ('pm.cert_window', 'open')])
            self.assertEqual(ops.count(('pm.cert_window', 'open')), 1)
            self.assertEqual(ops.count(('pm.cert_window', 'close')), 1)
            self.assertGreater(ops.index(('pm.cert_window', 'close')), ops.index(('pm.cert_window', 'open')))
            self.assertEqual({op for op in ops if op[0] != 'pm.cert_window'}, {('pm.cert_check', None)},
                             'besides the window, only checks: the ledger before it, the guard on the page it opened')
            self.assertEqual(w.vault.windows, [('open', LAN), ('close', LAN)], 'one host, opened once, closed')
            self.assertGreaterEqual(len(w.chromium.reloads), 2, 'reloaded until Chromium lets it proceed')
            proceed = w.chromium.calls.index(('page.cert_proceed', 'T1'))
            self.assertEqual(w.chromium.calls[proceed - 1], ('page.certificate', 'T1'), 'read again right before')
            self.assertFalse(w.chromium.closed, 'the page it opened is in the ledger: the guard keeps it')
            self.assertNotIn('T1', w.ctl.certs.showing())
            self.nothing_written(self, w)
            requests = [c for c in w.vault.calls if c['operation'] == 'pm.cert_window']
            self.assertTrue(all(r['on_behalf'] == 'controller' and r['label'] == certs.LEDGER_LABEL for r in requests))
            w.nowhere(self, PASSWORD)
        self.world(body)

    def test_no_window_and_no_proceed_without_an_exception_for_that_host_and_leaf(self):
        async def body(w):
            self.accept(w, leaf=OTHER_LEAF)             # another certificate of that host
            w.chromium.show('T1')
            await w.until(lambda: ('pm.cert_check', None) in self.broker_ops(w))
            await self.certificates_settled(w)
            self.assertEqual(w.vault.windows, [])
            self.assertEqual((w.chromium.proceeded, w.chromium.reloads), ([], []))
            self.assertEqual(w.ctl.certs.showing(), ['T1'], 'the warning stays; the backstop holds')
            result = await w.ctl.certs.apply('T1', LAN, LEAF, on_behalf='owner_ui')
            self.assertEqual(result, {'proceeded': False, 'why': 'not_accepted'})
            self.assertEqual(w.vault.windows, [])
        self.world(body)

    def test_a_public_host_is_never_applied(self):
        async def body(w):
            w.chromium.show('T1', host='example.test')
            await self.certificates_settled(w)
            self.assertEqual(self.broker_ops(w), [], 'not even asked')
            self.assertEqual(w.ctl.certs.status()['interstitials'][0]['private'], False)
        self.world(body)

    def test_the_leaf_is_read_again_on_the_same_tab_before_proceeding(self):
        async def body(w):
            self.accept(w)
            w.chromium.show('T1', announce=False)
            original = w.chromium.certificate

            def swapped(params):
                out = original(params)
                if out.get('overridable'):
                    w.chromium.tabs['T1']['leaf'] = OTHER_LEAF      # another device answers now
                    out = original(params)
                return out
            w.site.hooks['page.certificate'] = swapped
            result = await w.ctl.certs.apply('T1', LAN, LEAF, on_behalf='owner_ui')
            self.assertEqual(result, {'proceeded': False, 'why': 'certificate_changed'})
            self.assertEqual(w.chromium.proceeded, [])
            self.assertEqual(w.vault.windows, [('open', LAN), ('close', LAN)])
        self.world(body)

    def test_the_window_closes_on_every_path(self):
        cases = {
            'the engine stops during a reload': (lambda w: w.site.hooks.__setitem__(
                'cdp.send', lambda p: (_ for _ in ()).throw(EngineUnavailable('gone', sent=True))), 'engine_unavailable'),
            'the engine refuses the proceed': (lambda w: w.site.hooks.__setitem__(
                'page.cert_proceed', lambda p: (_ for _ in ()).throw(EngineError(-32001, 'certificate_changed',
                                                                                 {'refusal': 'certificate_changed'}))),
                                               'certificate_changed'),
            'the tab closes': (lambda w: w.site.hooks.__setitem__(
                'page.certificate', lambda p: (_ for _ in ()).throw(EngineError(-32001, 'target_gone',
                                                                                {'refusal': 'target_gone'}))), 'tab_gone'),
            'Chromium never lets it proceed': (lambda w: w.chromium.tabs['T1'].update(need=10 ** 6), 'window_timeout'),
            'the tab leaves the warning': (lambda w: w.chromium.tabs['T1'].update(interstitial=False),
                                           'not_interstitial'),
        }
        for name, (prepare, why) in cases.items():
            with self.subTest(name):
                async def body(w):
                    self.accept(w)
                    w.chromium.show('T1', announce=False)
                    prepare(w)
                    with patch.object(certs, 'WINDOW_MARGIN', ce_pm_api.CERT_WINDOW_S - 0.2), \
                            patch.object(certs, 'RELOAD_WAIT', 0.01), patch.object(certs, 'asyncio', CertClock()):
                        result = await w.ctl.certs.apply('T1', LAN, LEAF, on_behalf='owner_ui')
                    self.assertEqual(result, {'proceeded': False, 'why': why})
                    self.assertEqual(w.vault.windows, [('open', LAN), ('close', LAN)])
                    self.assertEqual(w.chromium.proceeded, [])
                self.world(body)

        async def lost(w):
            # The open's answer was lost (it may have been written): closed all the same.
            self.accept(w)
            w.chromium.show('T1', announce=False)
            w.vault.fail['pm.cert_window:open'] = 'reset'
            result = await w.ctl.certs.apply('T1', LAN, LEAF, on_behalf='owner_ui')
            self.assertEqual(result, {'proceeded': False, 'why': 'window_unknown_outcome'})
            self.assertEqual([c['state'] for c in w.vault.calls if c['operation'] == 'pm.cert_window'], ['prepare', 'open', 'close'])

        async def bug(w):
            self.accept(w)
            w.chromium.show('T1', announce=False)
            w.site.hooks['page.certificate'] = lambda p: 1 / 0          # a bug in the engine answer's handling
            with self.assertRaises(Exception):
                await w.ctl.certs.apply('T1', LAN, LEAF, on_behalf='owner_ui')
            self.assertEqual(w.vault.windows, [('open', LAN), ('close', LAN)])
        self.world(lost)
        self.world(bug)

    def test_an_automatic_flow_that_did_not_proceed_waits_before_it_tries_again(self):
        async def body(w):
            self.accept(w)
            clock = CertClock()
            w.ctl.certs.clock = clock.time
            with patch.object(certs, 'WINDOW_MARGIN', ce_pm_api.CERT_WINDOW_S - 0.2), \
                    patch.object(certs, 'RELOAD_WAIT', 0.01), patch.object(certs, 'asyncio', clock):
                w.chromium.show('T1', reloads_needed=10 ** 6)
                await w.until(lambda: w.vault.windows[-1:] == [('close', LAN)])
                await self.certificates_settled(w)
                opened = len(w.vault.windows)
                clock.now += 0.3
                w.chromium.show('T1', reloads_needed=10 ** 6)          # its next reload shows it again
                await self.certificates_settled(w)
            self.assertEqual(len(w.vault.windows), opened, 'paused: no window again for AUTO_PAUSE')
        self.world(body)


# ======================================================================================================
# The guard: a document with a certificate error the ledger does not hold closes its tab
# ======================================================================================================

class GuardTests(CertCase):
    def loaded(self, w, target='T1', host=LAN, leaf=LEAF, main=True):
        w.site.on_event('event.certificate', {'state': 'loaded', 'target_id': target, 'frame_id': target if main else 'F1',
                                              'main_frame': main, 'loader_id': 'L-1', 'host': host, 'error': None,
                                              'leaf_sha256': leaf, 'remote_address': LAN})

    def test_an_unlisted_revoked_public_or_unknown_document_closes_its_tab_and_writes_nothing(self):
        cases = {'not in the ledger': (LAN, OTHER_LEAF, 'not_in_ledger', True),
                 'a public host remembered from before': ('example.test', LEAF, 'public_host', False),
                 'a leaf Chromium did not give': (LAN, None, 'certificate_unknown', False),
                 'a subframe': (NAS, LEAF, 'not_in_ledger', True)}
        for name, (host, leaf, why, asked) in cases.items():
            with self.subTest(name):
                async def body(w):
                    self.accept(w)
                    self.loaded(w, host=host, leaf=leaf, main=name != 'a subframe')
                    await w.until(lambda: w.chromium.closed)
                    await self.certificates_settled(w)
                    self.assertEqual(w.chromium.closed, ['T1'])
                    entry = w.ctl.certs.status()['guard_closed'][-1]
                    self.assertEqual((entry['target'], entry['host'], entry['why'], entry['closed']), ('T1', host, why, True))
                    self.assertEqual(entry['frame'], 'subframe' if name == 'a subframe' else 'main')
                    events = [e for e in w.ctl.control.events.items if e['kind'] == 'certificate']
                    self.assertEqual(events[-1]['change'], 'closed')
                    self.assertEqual(bool([c for c in w.vault.calls if c['operation'] == 'pm.cert_check']), asked)
                    self.nothing_written(self, w)
                    journal = (w.config.state / 'journal.jsonl').read_text()
                    self.assertIn('certificate.guard', journal)
                    self.assertNotIn(LEAF, journal, 'no digest in the journal')
                self.world(body)

    def test_an_accepted_error_document_still_closes_without_a_private_connected_address(self):
        for address, code in ((None, 'address_unknown'), ('', 'address_unknown'),
                              ('203.0.113.9', 'address_public'), ('100.64.0.16', 'address_public')):
            with self.subTest(address=address):
                async def body(w):
                    self.accept(w, host=NAS)
                    await w.ctl.certs.guard({'target_id': 'T1', 'host': NAS, 'leaf_sha256': LEAF,
                        'main_frame': True, 'remote_address': address})
                    self.assertEqual(w.chromium.closed, ['T1'])
                    self.assertEqual(w.ctl.certs.closed[-1]['why'], code)
                    self.assertFalse(any(c['operation'] == 'pm.cert_check' for c in w.vault.calls),
                                     'an accepted ledger entry cannot replace connected-address proof')
                self.world(body, accounts=((PROD, '/lan/nas/admin/', ('https://nas.lan',)),))

    def test_an_accepted_document_with_a_private_connected_ipv6_address_stays_open(self):
        async def body(w):
            self.accept(w)
            await w.ctl.certs.guard({'target_id': 'T1', 'host': LAN, 'leaf_sha256': LEAF,
                'main_frame': True, 'remote_address': '[fd00::5]'})
            self.assertEqual(w.chromium.closed, [])
        self.world(body)

    def test_an_accepted_document_stays_and_a_revoked_one_closes_at_its_next_load(self):
        async def body(w):
            self.accept(w)
            self.loaded(w)
            await w.until(lambda: [c for c in w.vault.calls if c['operation'] == 'pm.cert_check'])
            await self.certificates_settled(w)
            self.assertEqual(w.chromium.closed, [])
            # Revoked while Chromium still remembers its decision: the next load is closed.
            await w.ctl.broker.call({'operation': 'pm.cert', 'alias': PROD, 'action': 'revoke', 'host': LAN,
                                     'account': w.vault.held('/lan/nas/admin/', PROD)['record']['id']},
                                    on_behalf='owner_ui')
            self.loaded(w)
            await w.until(lambda: w.chromium.closed)
            await self.certificates_settled(w)
            self.assertEqual(w.ctl.certs.status()['guard_closed'][-1]['why'], 'not_in_ledger')
        self.world(body)

    def test_the_agent_that_held_the_lease_is_refused_once_on_its_next_call(self):
        async def body(w):
            agent = w.session('orca_agent')
            w.ctl.control.acquire(agent, 'reach the nas')
            self.loaded(w, leaf=OTHER_LEAF)
            await w.until(lambda: w.chromium.closed)
            await self.certificates_settled(w)
            conn = FakeConn(agent)
            first = await tools.call(w.ctl, conn, {'name': 'browser_lease', 'arguments': {'action': 'status'}}, 1)
            payload = json.loads(first['content'][0]['text'])
            self.assertEqual(payload['refused'], 'certificate_guard')
            self.assertEqual(payload['closed'], [{'target': 'T1', 'host': LAN, 'why': 'not_in_ledger', 'closed': True}])
            second = await tools.call(w.ctl, conn, {'name': 'browser_lease', 'arguments': {'action': 'status'}}, 2)
            self.assertFalse(second['isError'], 'told once')
            other = w.session('coding_worker')
            third = await tools.call(w.ctl, FakeConn(other), {'name': 'browser_lease', 'arguments': {'action': 'status'}}, 3)
            self.assertFalse(third['isError'], 'only the lease holder is told')
        self.world(body)


class FakeConn:
    """An agent's MCP connection as tools.call uses it, with no engine session (an engine tool that gets past the
    controller's checks is answered engine_unavailable)."""

    def __init__(self, session):
        self.session = session
        self.peer = type('Peer', (), {'check': staticmethod(lambda: None)})()
        self.engine = type('NoEngine', (), {'ensure': staticmethod(self._gone), 'staging': None})()

    @staticmethod
    async def _gone():
        raise EngineUnavailable('no engine session in this test')

    def mark_sent(self, ident):
        pass


def refusal(result) -> str | None:
    if not result.get('isError'):
        return None
    return json.loads(result['content'][0]['text']).get('refused')


# ======================================================================================================
# The backstop: agents never click through a warning
# ======================================================================================================

class BackstopTests(CertCase):
    def test_unknown_or_malformed_startup_barrier_cannot_recover_from_an_old_closed_file(self):
        async def body(w):
            c, tick = w.ctl.certs, [100.0]
            c.clock = lambda: tick[0]
            original = w.ctl.broker.call
            for answer in ('unknown_outcome', None, {}, {'state': 'open'}):
                c.fence_ready = False
                async def unknown(request, **kw):
                    if request.get('state') == 'reset':
                        if isinstance(answer, str):
                            raise s.Coded(answer)
                        return answer
                    return await original(request, **kw)
                w.ctl.broker.call = unknown
                await c.rescan()
                tick[0] += 100000
                self.assertTrue(c.blocked(), 'an old safe CLOSED file does not settle the broker barrier')
                self.assertFalse(c.fence_ready)
            w.ctl.broker.call = original
            await c.rescan()
            self.assertFalse(c.blocked(), 'only the definite reset and safe recovery can release this hold')
        self.world(body)

    def test_queued_cancelled_open_is_fenced_by_close_or_later_reconciliation(self):
        for source in ('agent', 'owner'):
            for close_outcome in ('success', 'unknown', 'cancelled_twice'):
                with self.subTest(source=source, close_outcome=close_outcome):
                    async def body(w):
                        self.accept(w)
                        w.chromium.show('T1', announce=False)
                        c, tick = w.ctl.certs, [100.0]
                        c.clock = lambda: tick[0]
                        entered, release, landed = threading.Event(), threading.Event(), threading.Event()
                        closing, close_release = asyncio.Event(), asyncio.Event()
                        original = w.ctl.broker._call
                        def slow(request):
                            if request.get('operation') == 'pm.cert_window' and request['state'] == 'open':
                                entered.set()
                                if not release.wait(5):
                                    raise AssertionError('late open fixture was not released')
                                try:
                                    return original(request)
                                except s.Coded as e:
                                    self.assertEqual(e.code, 'refused')
                                finally:
                                    landed.set()
                            return original(request)
                        w.ctl.broker._call = slow      # the real Broker.call and asyncio.to_thread, not an async stub
                        call = w.ctl.broker.call
                        async def close(request, **kw):
                            if request.get('operation') == 'pm.cert_window' and request['state'] == 'close':
                                closing.set()
                                if close_outcome == 'unknown':
                                    raise s.Coded('unknown_outcome')
                                if close_outcome == 'cancelled_twice':
                                    await close_release.wait()
                            return await call(request, **kw)
                        w.ctl.broker.call = close
                        agent = w.session('orca_agent')
                        account = w.vault.held('/lan/nas/admin/', PROD)['record']['id']
                        op = (c.tool(agent, {'tab': 'T1'}) if source == 'agent' else
                              facade.UiFacade(w.ctl).cert_accept('T1', account))
                        task = asyncio.create_task(op)
                        try:
                            await w.until(entered.is_set)
                            task.cancel()
                            await closing.wait()
                            if close_outcome == 'cancelled_twice':
                                task.cancel()
                            with self.assertRaises(asyncio.CancelledError):
                                await task
                            self.assertFalse(c.window_active or c.busy or c.lock.locked() or w.ctl.control.lock.locked())
                            if close_outcome != 'success':
                                c.gone('T1')
                                tick[0] += 100000
                                self.assertFalse(c.fence_ready, 'an unanswered or twice-cancelled close is not ready')
                                self.assertTrue(c.blocked(), 'no elapsed timer settles the unanswered close')
                                self.assertIsNone(c.status()['unresolved_open_remaining_s'])
                            # A second, successful flow, navigation and reconnect must not erase the first open.
                            w.ctl.broker._call = original
                            w.ctl.broker.call = call
                            self.assertTrue((await c.apply('T1', LAN, LEAF, on_behalf='owner_ui'))['proceeded'])
                            c.navigated('T1', 'https://example.test', loader='NEXT')
                            c.gone('T1')
                            c.reset()
                            await c.rescan(c.begin_scan(w.ctl.engine.generation))
                            release.set()
                            await w.until(landed.is_set)
                            self.assertEqual(w.vault.windows[-1], ('close', LAN), 'the queued earlier open was refused')
                            tick[0] += 81.01
                            self.assertFalse(c.blocked(), 'durable retirement settled the queued earlier open')
                            tools.certificate_backstop(w.ctl, agent)
                            self.assertFalse(c.status()['unresolved_open'])
                            self.assertFalse(w.chromium.closed)
                            tick[0] += 100000.0
                            self.assertFalse(c.blocked(), 'no late writer remains, regardless of queue duration')
                            self.assertEqual(sum(state == 'open' for state, _ in w.vault.windows), 1)
                        finally:
                            release.set()
                            close_release.set()
                            if not task.done():
                                task.cancel()
                            await asyncio.gather(task, return_exceptions=True)
                            await w.until(landed.is_set)
                    self.world(body)

    def test_startup_barrier_rereads_policy_after_an_early_closed_snapshot(self):
        async def body(w):
            tick, wall = [100.0], [10000.0]
            policy = {'hosts': [], 'modified': 0.0}
            c = certs.Certs(w.ctl, clock=lambda: tick[0], wall=lambda: wall[0],
                            window_reader=lambda: (list(policy['hosts']), policy['modified']))
            w.ctl.certs = c
            c.status()                         # an early read sees an old, safe CLOSED file
            self.assertFalse(c.recovering)
            policy.update(hosts=[LAN], modified=wall[0])  # an older writer lands before startup reset
            original = w.ctl.broker.call
            async def broker(request, **kw):
                result = await original(request, **kw)
                if request.get('operation') == 'pm.cert_window' and request.get('state') == 'reset':
                    policy.update(hosts=[], modified=wall[0])
                return result
            w.ctl.broker.call = broker
            await c.rescan(c.begin_scan(w.ctl.engine.generation))
            self.assertTrue(c.fence_ready)
            self.assertEqual(policy['hosts'], [])
            self.assertTrue(c.blocked(), 'the barrier just closed OPEN policy; reload recovery still applies')
            self.assertEqual(c.status()['hold_remaining_s'], 81)
            tick[0] += 81.1
            self.assertFalse(c.blocked())
        self.world(body)

    def test_startup_reconciliation_and_flow_share_one_lock_and_unknown_close_stays_held(self):
        async def body(w):
            self.accept(w)
            w.chromium.show('T1', announce=False)
            c, tick = w.ctl.certs, [100.0]
            c.clock = lambda: tick[0]
            c.fence_ready = False
            reset_entered, reset_release, opened = asyncio.Event(), asyncio.Event(), asyncio.Event()
            original = w.ctl.broker.call
            async def broker(request, **kw):
                state = request.get('state')
                if state == 'reset':
                    reset_entered.set()
                    await reset_release.wait()
                if state == 'open':
                    opened.set()
                    await asyncio.Future()
                if state == 'close':
                    raise s.Coded('unknown_outcome')
                return await original(request, **kw)
            w.ctl.broker.call = broker
            reset = asyncio.create_task(c.reconcile_window())
            await reset_entered.wait()
            acquiring = asyncio.Event()
            acquire = c.lock.acquire
            async def acquire_flow_lock():
                acquiring.set()
                return await acquire()
            with patch.object(c.lock, 'acquire', side_effect=acquire_flow_lock):
                flow = asyncio.create_task(c.apply('T1', LAN, LEAF, on_behalf='controller'))
                await acquiring.wait()
                self.assertFalse(opened.is_set(), 'flow cannot overtake a pending reset acknowledgement')
            reset_release.set()
            await reset
            await opened.wait()
            flow.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await flow
            tick[0] = 100000.0
            self.assertTrue(c.blocked())
            self.assertFalse(c.fence_ready)
            self.assertEqual(c.fence_error, 'unknown_outcome')
        self.world(body)

    def test_cancel_before_open_in_agent_and_owner_paths_never_sends_it_later(self):
        for source in ('agent', 'owner'):
            with self.subTest(source=source):
                async def body(w):
                    self.accept(w)
                    w.chromium.show('T1', announce=False)
                    c = w.ctl.certs
                    await w.ctl.control.lock.acquire()
                    account = w.vault.held('/lan/nas/admin/', PROD)['record']['id']
                    op = (c.tool(w.session('orca_agent'), {'tab': 'T1'}) if source == 'agent' else
                          facade.UiFacade(w.ctl).cert_accept('T1', account))
                    task = asyncio.create_task(op)
                    try:
                        await w.until(lambda: c.window_active)
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                    finally:
                        w.ctl.control.lock.release()
                    self.assertFalse(w.vault.windows or c.window_active or c.lock.locked())
                    self.assertFalse(c.blocked())
                self.world(body)

    def test_reset_after_send_and_ambiguous_open_are_settled_by_permit_retirement(self):
        for outcome in ('reset_after_send', 'unknown_outcome', 'unavailable'):
            with self.subTest(outcome=outcome):
                async def body(w):
                    self.accept(w)
                    w.chromium.show('T1', announce=False)
                    c, tick = w.ctl.certs, [100.0]
                    c.clock = lambda: tick[0]
                    original = w.ctl.broker._call
                    release, landed = threading.Event(), threading.Event()
                    workers = []
                    def late(request):
                        if release.wait(5):
                            try:
                                original(request)
                            except s.Coded as e:
                                self.assertEqual(e.code, 'refused')
                            finally:
                                landed.set()
                    def lost(request):
                        if request.get('operation') == 'pm.cert_window' and request['state'] == 'open':
                            # A broker can lose its socket before its worker finishes the write. The real
                            # Broker.to_thread returns the reset while this independent request still runs.
                            worker = threading.Thread(target=late, args=(request,))
                            workers.append(worker)
                            worker.start()
                            if outcome == 'reset_after_send':
                                raise ConnectionResetError('synthetic reset after send')
                            raise s.Coded(outcome)
                        return original(request)
                    w.ctl.broker._call = lost
                    try:
                        out = await c.apply('T1', LAN, LEAF, on_behalf='controller')
                        self.assertFalse(out['proceeded'])
                        self.assertEqual(w.vault.windows[-1], ('close', LAN))
                        release.set()
                        await w.until(landed.is_set)
                        self.assertEqual(w.vault.windows, [('close', LAN)])
                        tick[0] = 121.0
                        self.assertFalse(c.blocked())
                        self.assertFalse(c.status()['unresolved_open'])
                        self.assertFalse(w.chromium.reloads or w.chromium.proceeded)
                    finally:
                        release.set()
                        for worker in workers:
                            worker.join(5)
                self.world(body)

    def test_unknown_close_has_no_timer_escape_and_later_reconciliation_settles_it(self):
        async def body(w):
            self.accept(w)
            w.chromium.show('T1', announce=False)
            c, tick = w.ctl.certs, [100.0]
            c.clock = lambda: tick[0]
            w.vault.fail['pm.cert_window:open'] = 'unknown_outcome'
            w.vault.fail['pm.cert_window:close'] = 'unknown_outcome'
            self.assertFalse((await c.apply('T1', LAN, LEAF, on_behalf='controller'))['proceeded'])
            tick[0] = 100000.0
            self.assertTrue(c.blocked(), 'no amount of elapsed send time proves a queued write has ended')
            self.assertTrue(c.status()['unresolved_open'])
            self.assertIsNone(c.status()['unresolved_open_remaining_s'])
            w.vault.fail.clear()
            self.assertTrue((await c.apply('T1', LAN, LEAF, on_behalf='owner_ui'))['proceeded'])
            tick[0] += 19.99
            self.assertTrue(c.blocked(), 'even definitive retirement preserves the reload margin')
            tick[0] += .02
            self.assertFalse(c.blocked())
        self.world(body)

    def test_no_effect_open_refusals_do_not_leave_an_unresolved_open(self):
        for refusal in ('refused', 'address_public', 'address_unknown', 'not_sent'):
            with self.subTest(refusal=refusal):
                async def body(w):
                    self.accept(w)
                    w.chromium.show('T1', announce=False)
                    c, tick = w.ctl.certs, [100.0]
                    c.clock = lambda: tick[0]
                    original = w.ctl.broker._call
                    def failed(request):
                        if request.get('operation') == 'pm.cert_window' and request['state'] == 'open':
                            if refusal == 'not_sent':
                                raise FileNotFoundError('synthetic absent socket')
                            raise s.Coded(refusal)
                        return original(request)
                    w.ctl.broker._call = failed
                    out = await c.apply('T1', LAN, LEAF, on_behalf='controller')
                    self.assertFalse(out['proceeded'])
                    self.assertFalse(c.status()['unresolved_open'])
                    self.assertEqual(w.vault.windows, [('close', LAN)])
                    tick[0] = 120.01
                    self.assertFalse(c.blocked())
                self.world(body)

    def test_future_closed_policy_recovers_once_from_monotonic_observation_but_unknown_and_open_do_not(self):
        async def body(w):
            with tempfile.TemporaryDirectory() as tmp:
                path = pathlib.Path(tmp) / 'window.json'
                tick = [100.0]
                def write(hosts):
                    path.write_text(json.dumps({ce_pm_api.CERT_WINDOW_KEY: hosts}))
                    path.chmod(0o644)
                    os.utime(path, (87400, 87400))
                def read():
                    return certs.read_window(path, trusted_uid=os.geteuid())
                c = certs.Certs(w.ctl, clock=lambda: tick[0], wall=lambda: 1000.0, window_reader=read)
                await c.rescan()
                self.assertTrue(c.blocked(), 'missing policy is unknown')
                write([])
                self.assertTrue(c.blocked())
                deadline = c.hold_until
                for value in (110.0, 160.0, 180.99):
                    tick[0] = value
                    self.assertTrue(c.blocked())
                    self.assertEqual(c.hold_until, deadline, 'repeated blocked reads cannot restart the allowance')
                tick[0] = 181.01
                self.assertFalse(c.blocked(), 'safe CLOSED future mtime needs only 60+1+20 monotonic seconds')
                for hosts in ([NAS], []):
                    write(hosts)
                    c = certs.Certs(w.ctl, clock=lambda: tick[0], wall=lambda: 1000.0, window_reader=read)
                    await c.rescan()
                    self.assertTrue(c.blocked())
                    if not hosts:
                        path.chmod(0o600)    # unknown may not be released by the earlier closed observation
                    tick[0] += 10000
                    self.assertTrue(c.blocked(), 'an open or unsafe file stays fail closed past every deadline')
                    write([])
                    self.assertTrue(c.blocked())
                    tick[0] += 81.01
                    self.assertFalse(c.blocked(), 'a newly proven safe close starts recovery')
        self.world(body)

    def test_reconnect_status_scan_retries_then_exhausts_with_diagnostics(self):
        for failures in (1, 3):
            with self.subTest(failures=failures):
                async def body(w):
                    c = w.ctl.certs
                    attempts = []
                    def status(params):
                        attempts.append(1)
                        if len(attempts) <= failures:
                            raise EngineUnavailable('synthetic failed status')
                        return {'targets': []}
                    w.site.hooks['engine.status'] = status
                    with patch.object(certs, 'SCAN_RETRY_WAIT', .01):
                        await c.rescan()
                    state = c.status()
                    self.assertEqual(len(attempts), min(3, failures + 1))
                    self.assertEqual(c.blocked(), failures == 3)
                    self.assertEqual(state['scan_exhausted'], failures == 3)
                    self.assertEqual(state['scan_attempts'], len(attempts))
                    self.assertEqual(state['scan_error'], 'engine_unavailable' if failures == 3 else None)
                    self.assertEqual(state['recovering'], False)
                    self.assertEqual(state['window_active'], False)
                    if failures == 3:
                        with self.assertRaises(Refused) as caught:
                            tools.certificate_backstop(w.ctl, w.session('orca_agent'))
                        self.assertTrue(caught.exception.details['certificates']['scan_exhausted'])
                        w.site.hooks['engine.status'] = lambda p: {'targets': []}
                        await c.rescan(c.begin_scan(2))
                        self.assertFalse(c.blocked(), 'a fresh generation gets its own retry budget')
                self.world(body)

    def test_a_new_future_dated_close_gets_its_own_allowance(self):
        async def body(w):
            tick, modified = [100.0], [87400.0]
            c = certs.Certs(w.ctl, clock=lambda: tick[0], wall=lambda: 1000.0,
                            window_reader=lambda: ([], modified[0]))
            await c.rescan()
            self.assertTrue(c.blocked())
            self.assertEqual(c.hold_until, 181.0)
            tick[0], modified[0] = 180.0, 87401.0
            self.assertTrue(c.blocked())
            self.assertEqual(c.hold_until, 261.0, 'a newly written close may still be effective in Chromium')
            tick[0] = 200.0
            self.assertTrue(c.blocked())
            self.assertEqual(c.hold_until, 261.0, 'the same closed file does not restart the deadline')
            tick[0] = 261.01
            self.assertFalse(c.blocked())
        self.world(body)

    def test_a_failed_old_scan_cannot_retry_or_release_a_newer_generation(self):
        async def body(w):
            c = w.ctl.certs
            entered, release = asyncio.Event(), asyncio.Event()
            attempts = []
            async def status(params):
                attempts.append(1)
                entered.set()
                await release.wait()
                raise EngineUnavailable('old generation failed')
            w.site.hooks['engine.status'] = status
            old = asyncio.create_task(c.rescan())
            await entered.wait()
            current = c.begin_scan(2)
            release.set()
            with patch.object(certs, 'SCAN_RETRY_WAIT', .01):
                await old
            self.assertTrue(c.blocked())
            self.assertEqual(c.status()['scan_attempts'], 0, 'old failure cannot alter new diagnostics')
            self.assertEqual(len(attempts), 1)
            w.site.hooks['engine.status'] = lambda p: {'targets': []}
            await c.rescan(current)
            self.assertFalse(c.blocked())
        self.world(body)

    def test_network_error_classification_releases_only_the_matching_document(self):
        async def body(w):
            c = w.ctl.certs
            c.navigated('T1', 'chrome-error://chromewebdata/', 'https://gone.lan/', 'DNS')
            self.assertTrue(c.blocked(), 'classification starts held synchronously')
            self.assertEqual(c.status()['interstitials'], [], 'an unclassified failure is no certificate warning')
            self.assertEqual(await facade.UiFacade(w.ctl).cert_tabs(), {'tabs': []})
            c.event({'state': 'none', 'target_id': 'T1', 'loader_id': 'OLD'})
            self.assertTrue(c.blocked())
            c.event({'state': 'none', 'target_id': 'T1', 'loader_id': 'DNS'})
            self.assertFalse(c.blocked())
            self.assertFalse(c.pending)
            c.navigated('T1', 'chrome-error://chromewebdata/', 'https://gone.lan/', 'REFUSED')
            c.event({'state': 'interstitial', 'target_id': 'T1', 'loader_id': 'DNS', 'host': NAS, 'error': ERROR})
            self.assertFalse(c.tabs, 'an obsolete certificate read cannot offer the next error document')
            c.event({'state': 'interstitial', 'target_id': 'T1', 'loader_id': 'REFUSED', 'host': NAS, 'error': ERROR})
            self.assertEqual(c.status()['interstitials'][0]['error'], ERROR)
            c.event({'state': 'none', 'target_id': 'T1', 'loader_id': 'DNS'})
            self.assertTrue(c.blocked(), 'an old non-certificate answer cannot release a newer warning')
            c.gone('T1')
            self.assertFalse(c.blocked())
        self.world(body)

    def test_obsolete_scan_cannot_release_a_newer_connections_hold_or_report_old_documents(self):
        async def body(w):
            entered, release = asyncio.Event(), asyncio.Event()
            c = w.ctl.certs
            async def documents(params):
                entered.set()
                await release.wait()
                return {'documents': [{'certificate_error': True, 'host': LAN, 'target_id': 'T1'}]}
            w.site.hooks['page.certificate_documents'] = documents
            old = asyncio.create_task(c.rescan())
            await entered.wait()
            c.reset()
            current = c.begin_scan(2)
            release.set()
            await old
            self.assertTrue(c.blocked(), 'the old generation cannot clear the reconnect hold')
            self.assertEqual(w.chromium.closed, [], 'stale scans produce no guard operations')
            w.site.hooks.pop('page.certificate_documents')
            await c.rescan(current)
            self.assertFalse(c.blocked())
        self.world(body)

    def test_restart_recovers_open_windows_and_a_recent_closes_full_margin(self):
        async def body(w):
            tick, wall = [100.0], [1000.0]
            state = [([NAS], 990.0)]
            def fresh():
                return certs.Certs(w.ctl, clock=lambda: tick[0], wall=lambda: wall[0], window_reader=lambda: state[0])
            c = fresh()
            await c.rescan()
            self.assertFalse(c.scanning)
            self.assertTrue(c.blocked(), 'scan completion cannot admit input into a prior controllers open window')
            tick[0], wall[0] = 200.0, 1100.0
            self.assertTrue(c.blocked(), 'an unexpectedly still-open file fails closed after its deadline too')
            state[0] = ([], 1100.0)
            self.assertTrue(c.blocked())
            c = fresh()                      # another controller restart just after close
            await c.rescan()
            tick[0] = 280.99
            self.assertTrue(c.blocked())
            tick[0] = 281.01
            self.assertFalse(c.blocked(), 'the startup deadline was converted to a monotonic hold')
        self.world(body)

    def test_restart_unknown_or_unreadable_window_stays_closed_to_agents_until_a_safe_read(self):
        async def body(w):
            for fail in (OSError('unreadable'), ValueError('unknown state'), TypeError('bad state')):
                def reader():
                    raise fail
                c = certs.Certs(w.ctl, window_reader=reader)
                await c.rescan()
                self.assertTrue(c.blocked())
                c.window_reader = lambda: ([], 0.0)
                self.assertFalse(c.blocked(), 'a safe old closed state permits recovery')
        self.world(body)

    def test_cancelled_and_unknown_window_requests_keep_a_hold_and_never_resume_proceed(self):
        for stage in ('open', 'reload', 'close', 'waiting'):
            with self.subTest(stage=stage):
                async def body(w):
                    self.accept(w)
                    w.chromium.show('T1', announce=False)
                    c = w.ctl.certs
                    c.clock = lambda: 100.0
                    entered = asyncio.Event()
                    original = w.ctl.broker.call
                    async def broker(request, **kw):
                        if request.get('operation') == 'pm.cert_window' and request['state'] == stage:
                            entered.set()
                            await asyncio.Future()
                        if request.get('state') == 'close' and stage != 'close':
                            raise s.Coded('unknown_outcome')
                        return await original(request, **kw)
                    w.ctl.broker.call = broker
                    async def engine(*args, **kw):
                        entered.set()
                        await asyncio.Future()
                    if stage == 'reload':
                        c._engine = engine
                    if stage == 'waiting':
                        await w.ctl.control.lock.acquire()
                    task = asyncio.create_task(c.apply('T1', LAN, LEAF, on_behalf='controller'))
                    if stage == 'waiting':
                        await w.until(lambda: c.window_active)
                    else:
                        await entered.wait()
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                    self.assertFalse(c.window_active)
                    self.assertFalse(c.busy)
                    self.assertFalse(c.lock.locked())
                    if stage == 'waiting':
                        w.ctl.control.lock.release()
                        self.assertFalse(w.vault.windows, 'a cancelled waiter never opens a window later')
                    else:
                        self.assertFalse(w.ctl.control.lock.locked())
                        self.assertGreaterEqual(c.hold_until, 181.0, 'unknown/interrupted close includes guard and reload margin')
                    if stage != 'close':
                        self.assertFalse(w.chromium.proceeded, 'cancelled input never sends the remaining Proceed')
                self.world(body)

    def test_an_unknown_open_is_closed_without_proceed_and_keeps_the_margin(self):
        async def body(w):
            self.accept(w)
            w.chromium.show('T1', announce=False)
            w.vault.fail['pm.cert_window:open'] = 'unknown_outcome'
            out = await w.ctl.certs.apply('T1', LAN, LEAF, on_behalf='controller')
            self.assertEqual(out['why'], 'window_unknown_outcome')
            self.assertEqual(w.vault.windows, [('close', LAN)])
            self.assertTrue(w.ctl.certs.blocked())
            self.assertFalse(w.chromium.reloads)
            self.assertFalse(w.chromium.proceeded)
        self.world(body)

    def test_every_window_flow_drains_inflight_typing_and_discards_its_remainder(self):
        for source in ('automatic', 'owner', 'agent'):
            with self.subTest(source=source):
                async def body(w):
                    self.accept(w)
                    agent = w.session('orca_agent')
                    w.ctl.control.observed(agent, 'desktop', w.ctl.control.epoch)
                    entered, release = asyncio.Event(), asyncio.Event()
                    delivered = []

                    async def runner(argv, *, stdin=None, **kw):
                        if argv[1:2] != ['type']:
                            return 0, b'', b''
                        entered.set()
                        await release.wait()
                        delivered.append(len(stdin))
                        return 0, b'', b''

                    w.ctl.desktop = desktop.Desktop(w.config, runner=runner)
                    typing = asyncio.create_task(tools.desktop(w.ctl, agent, {'action': 'type', 'text': 'x' * 4000}))
                    await entered.wait()
                    w.chromium.show('T2', announce=False)
                    if source == 'automatic':
                        info = {'host': LAN, 'sha256': LEAF, 'private': True, 'error': ERROR, 'loader': 'L-ERR-T2'}
                        w.ctl.certs.tabs['T2'] = info
                        operation = w.ctl.certs.auto('T2', info)
                    elif source == 'owner':
                        account = w.vault.held('/lan/nas/admin/', PROD)['record']['id']
                        operation = facade.UiFacade(w.ctl).cert_accept('T2', account)
                    else:
                        operation = w.ctl.certs.tool(agent, {'tab': 'T2'})
                    flow = asyncio.create_task(operation)
                    try:
                        # The flow must close admission before waiting for the running input's lock.
                        await w.until(lambda: w.ctl.certs.window_active)
                        self.assertEqual(w.vault.windows, [], 'no window may open while the keyboard call runs')
                        release.set()
                        with self.assertRaises(Refused) as caught:
                            await typing
                        self.assertEqual(caught.exception.code, 'certificate_interstitial')
                        await asyncio.wait_for(flow, 5)
                        self.assertEqual(w.vault.windows, [('open', LAN), ('close', LAN)])
                        self.assertLess(sum(delivered), 4000, 'refused input never finishes its remainder')
                    finally:
                        release.set()
                        await asyncio.gather(typing, flow, return_exceptions=True)
                self.world(body)

    def test_a_window_opened_while_input_waits_blocks_engine_and_desktop_dispatch(self):
        async def body(w):
            agent = w.session('orca_agent')
            w.ctl.control.acquire(agent, 'certificate backstop')
            w.ctl.control.observed(agent, 'page', w.ctl.control.epoch)
            w.ctl.control.observed(agent, 'desktop', w.ctl.control.epoch)
            agent.tab_generation = w.ctl.engine.generation
            conn = FakeConn(agent)
            async def ensure():
                pass
            conn.engine.ensure = ensure
            async def input_gate():
                w.ctl.certs.window_active = True
            w.ctl.control.input_gate = input_gate
            for name, args in (('browser_click', {}), ('browser_desktop', {'action': 'key', 'keys': 'Return'})):
                w.ctl.certs.window_active = False
                result = await tools.call(w.ctl, conn, {'name': name, 'arguments': args}, 1)
                self.assertEqual(refusal(result), 'certificate_interstitial', name)
        with patch.object(server, 'Desktop', side_effect=lambda cfg: FakeDesktop()):
            self.world(body)

    def test_window_hold_starts_before_open_and_survives_close_without_a_known_warning(self):
        async def body(w):
            self.accept(w)
            w.chromium.show('T1', announce=False)
            agent = w.session('orca_agent')
            conn = FakeConn(agent)
            tick = [100.0]
            w.ctl.certs.clock = lambda: tick[0]
            original = w.ctl.broker.call

            async def attempt():
                self.assertEqual(w.ctl.certs.showing(), [])
                for name, args in (
                        ('browser_cdp', {'target': 'browser', 'method': 'Target.getTargets'}),
                        ('browser_click', {}), ('browser_desktop', {'action': 'key', 'keys': 'Return'})):
                    result = await tools.call(w.ctl, conn, {'name': name, 'arguments': args}, 1)
                    self.assertEqual(refusal(result), 'certificate_interstitial', name)

            async def broker(request, **kw):
                if request.get('operation') == 'pm.cert_window':
                    await attempt()       # before either open or close has answered
                return await original(request, **kw)

            w.ctl.broker.call = broker
            result = await w.ctl.certs.apply('T1', LAN, LEAF, on_behalf='controller')
            self.assertTrue(result['proceeded'])
            for elapsed in (0, 12, 19.99):
                tick[0] = 100 + elapsed
                await attempt()
            tick[0] = 120.01
            self.assertNotEqual(refusal(await tools.call(w.ctl, conn,
                {'name': 'browser_click', 'arguments': {}}, 2)), 'certificate_interstitial')
        with patch.object(server, 'Desktop', side_effect=lambda cfg: FakeDesktop()):
            self.world(body)

    def test_failed_close_holds_until_broker_deadline_and_reload_margin(self):
        async def body(w):
            self.accept(w)
            w.chromium.show('T1', announce=False)
            tick = [100.0]
            w.ctl.certs.clock = lambda: tick[0]
            w.vault.fail['pm.cert_window:close'] = 'unavailable'
            self.assertTrue((await w.ctl.certs.apply('T1', LAN, LEAF, on_behalf='controller'))['proceeded'])
            agent = w.session('orca_agent')
            for elapsed in (0, 60, 79.99):
                tick[0] = 100 + elapsed
                result = await tools.call(w.ctl, FakeConn(agent), {'name': 'browser_click', 'arguments': {}}, 1)
                self.assertEqual(refusal(result), 'certificate_interstitial')
            # Resetting the engine's observations cannot drop the window hold.
            w.ctl.certs.reset()
            tick[0] = 180
            result = await tools.call(w.ctl, FakeConn(agent), {'name': 'browser_click', 'arguments': {}}, 2)
            self.assertEqual(refusal(result), 'certificate_interstitial')
        self.world(body)

    def test_https_error_navigation_blocks_before_the_certificate_lookup(self):
        async def body(w):
            w.site.on_event('event.navigation', {'target_id': 'T2', 'frame_id': 'T2',
                'url': 'chrome-error://chromewebdata/', 'unreachable_url': 'https://nas.lan/', 'loader_id': 'L-ERR'})
            self.assertEqual(w.ctl.certs.showing(), ['T2'])
            result = await tools.call(w.ctl, FakeConn(w.session('orca_agent')),
                                     {'name': 'browser_click', 'arguments': {}}, 1)
            self.assertEqual(refusal(result), 'certificate_interstitial')
            self.assertFalse(w.vault.windows, 'pending observations never open a window by themselves')
        self.world(body)

    def test_reconnect_blocks_agent_calls_until_the_certificate_rescan_finishes(self):
        async def body(w):
            entered, release = asyncio.Event(), asyncio.Event()
            async def documents(params):
                entered.set()
                await release.wait()
                return {'documents': []}
            w.site.hooks['page.certificate_documents'] = documents
            await w.ctl._disconnected(1, 3)
            task = asyncio.create_task(w.ctl._connected(2))
            await entered.wait()
            try:
                result = await tools.call(w.ctl, FakeConn(w.session('orca_agent')),
                                         {'name': 'browser_click', 'arguments': {}}, 1)
                self.assertEqual(refusal(result), 'certificate_interstitial')
            finally:
                release.set()
                await task
        self.world(body)

    def test_live_reconnect_waits_for_certificate_checks_before_testing_tab_ownership(self):
        async def body(w):
            ctl = w.ctl
            generation = ctl.engine.generation
            agent = w.session('orca_agent')
            agent.tab_generation = generation
            conn = FakeConn(agent)
            sent, opened = [], []

            async def ensure():
                opened.append(True)

            conn.engine.ensure = ensure
            conn.mark_sent = sent.append
            entered, release = asyncio.Event(), asyncio.Event()

            async def documents(params):
                entered.set()
                await release.wait()
                return {'documents': []}

            w.site.hooks['page.certificate_documents'] = documents
            await ctl._disconnected(generation, 3)
            ctl.engine.generation = generation + 1
            connected = asyncio.create_task(ctl._connected(ctl.engine.generation))
            await asyncio.wait_for(entered.wait(), 2)
            try:
                self.assertEqual(ctl.engine.state, 'connected')
                self.assertTrue(ctl.targets_known)
                self.assertTrue(ctl.certs.scanning)
                self.assertEqual(ctl.certs.showing(), [], 'a scan hold needs no certificate warning')
                self.assertFalse(controller_tests.LiveEngineTests.reconnect_ready(ctl, generation))
                result = await tools.call(ctl, conn, {'name': 'browser_click', 'arguments': {}}, 1)
                self.assertEqual(refusal(result), 'certificate_interstitial')
                self.assertEqual(opened, [], 'certificate checks precede engine-session preparation')
                self.assertEqual(sent, [])
            finally:
                release.set()
                await connected

            self.assertTrue(controller_tests.LiveEngineTests.reconnect_ready(ctl, generation))
            self.assertFalse(controller_tests.LiveEngineTests.reconnect_ready(ctl, ctl.engine.generation), 'a new generation is required')
            with patch.object(ctl.engine, 'state', 'backoff'):
                self.assertFalse(controller_tests.LiveEngineTests.reconnect_ready(ctl, generation))
            with patch.object(ctl, 'targets_known', False):
                self.assertFalse(controller_tests.LiveEngineTests.reconnect_ready(ctl, generation))
            result = await tools.call(ctl, conn, {'name': 'browser_click', 'arguments': {}}, 2)
            self.assertEqual(refusal(result), 'own_tab_first', 'the scan finishing never grants tab ownership')
            self.assertEqual(len(opened), 1)
            self.assertEqual(sent, [])

            w.chromium.show('T1')
            self.assertFalse(controller_tests.LiveEngineTests.reconnect_ready(ctl, generation), 'a real warning also stays blocked')
            result = await tools.call(ctl, conn, {'name': 'browser_click', 'arguments': {}}, 3)
            self.assertEqual(refusal(result), 'certificate_interstitial')
            self.assertEqual(sent, [])

        with patch.object(server, 'Desktop', side_effect=lambda cfg: FakeDesktop()):
            self.world(body)

    def test_every_agent_cdp_call_waits_while_any_tab_shows_a_warning(self):
        async def body(w):
            self.accept(w, host=NAS)
            w.vault.window = NAS                  # the accepted leaf A's window is already open
            w.chromium.show('T2', host=NAS, leaf=OTHER_LEAF, announce=False)
            w.ctl.certs.tabs['T2'] = {'host': NAS, 'sha256': OTHER_LEAF, 'private': True, 'error': ERROR}
            attempts = (
                ('Page.addScriptToEvaluateOnNewDocument', {'source': 'certificateErrorPageController.proceed()',
                                                          'runImmediately': True}),
                ('Page.reload', {'scriptToEvaluateOnLoad': 'certificateErrorPageController.proceed()'}),
                ('Target.getTargets', {}),
            )
            for kind in ('orca_agent', 'coding_worker', 'hermes'):
                agent = w.session(kind)
                w.ctl.control.acquire(agent, 'certificate backstop')
                w.ctl.control.observed(agent, 'page', w.ctl.control.epoch)
                for target in ('T1', 'T2', 'browser'):
                    for method, params in attempts:
                        before = len(w.site.calls)
                        with self.assertRaises(Refused) as caught:
                            await tools.cdp(w.ctl, agent, {'target': target, 'method': method, 'params': params})
                        self.assertEqual(caught.exception.code, 'certificate_interstitial')
                        self.assertEqual(len(w.site.calls), before, 'nothing reaches the engine, on any target')
                w.ctl.control.release(agent)
            self.assertEqual(w.chromium.proceeded, [])
        with patch.object(server, 'Desktop', side_effect=lambda cfg: FakeDesktop()):
            self.world(body)

    def test_a_warning_discovered_during_target_lookup_also_blocks_dispatch(self):
        async def body(w):
            agent = w.session('orca_agent')
            w.ctl.control.acquire(agent, 'certificate backstop')
            w.ctl.control.observed(agent, 'page', w.ctl.control.epoch)

            async def lookup(*args):
                w.ctl.certs.tabs['T2'] = {'host': NAS, 'sha256': OTHER_LEAF, 'private': True, 'error': ERROR}
                return 'https://example.test/'

            before = len(w.site.calls)
            with patch.object(tools, '_not_reserved', side_effect=lookup), self.assertRaises(Refused) as caught:
                await tools.cdp(w.ctl, agent, {'target': 'T1', 'method': 'Page.reload'})
            self.assertEqual(caught.exception.code, 'certificate_interstitial')
            self.assertEqual(len(w.site.calls), before)
        with patch.object(server, 'Desktop', side_effect=lambda cfg: FakeDesktop()):
            self.world(body)

    def test_while_a_warning_shows_agents_get_no_tool_that_could_click_through(self):
        async def body(w):
            w.chromium.show('T1', host='example.test')            # never applied: it stays
            await w.until(lambda: w.ctl.certs.showing() == ['T1'])
            agent = w.session('orca_agent')
            conn = FakeConn(agent)
            refused = {}
            for name in sorted(policy.CERT_BACKSTOP):
                refused[name] = refusal(await tools.call(w.ctl, conn, {'name': name, 'arguments': {}}, 1))
            self.assertEqual(set(refused.values()), {'certificate_interstitial'}, refused)
            for name in ('browser_evaluate', 'browser_click', 'browser_type', 'browser_press_key', 'browser_fill_form',
                         'browser_mouse_click_xy', 'browser_drag', 'browser_keydown'):
                self.assertIn(name, policy.CERT_BACKSTOP)
            for name, args in (('browser_snapshot', {}), ('browser_navigate', {'url': 'https://example.test/'}),
                               ('browser_tabs', {'action': 'list'})):
                self.assertNotEqual(refusal(await tools.call(w.ctl, conn, {'name': name, 'arguments': args}, 2)),
                                    'certificate_interstitial', name)
            for action in ('key', 'type', 'click'):
                got = await tools.call(w.ctl, conn, {'name': 'browser_desktop', 'arguments': {
                    'action': action, 'keys': 'Return', 'text': 'thisisunsafe', 'x': 1, 'y': 1}}, 3)
                self.assertEqual(refusal(got), 'certificate_interstitial', action)
            for method in ('Runtime.evaluate', 'Input.dispatchKeyEvent', 'Input.insertText', 'Debugger.evaluateOnCallFrame',
                           'DOM.focus'):
                got = await tools.call(w.ctl, conn, {'name': 'browser_cdp', 'arguments': {
                    'target': 'T1', 'method': method, 'params': {'expression': 'certificateErrorPageController.proceed()'}}}, 4)
                self.assertEqual(refusal(got), 'certificate_interstitial', method)
            # The owner's own sessions are not agents.
            owner = w.session('owner')
            self.assertNotEqual(refusal(await tools.call(w.ctl, FakeConn(owner), {'name': 'browser_click', 'arguments': {}}, 5)),
                                'certificate_interstitial')
            # Leaving the warning lifts it.
            w.site.on_event('event.navigation', {'target_id': 'T1', 'frame_id': 'T1', 'url': 'https://example.test/',
                                                 'loader_id': 'L-LEFT'})
            self.assertEqual(w.ctl.certs.showing(), [])
            self.assertNotEqual(refusal(await tools.call(w.ctl, conn, {'name': 'browser_click', 'arguments': {}}, 6)),
                                'certificate_interstitial')
        self.world(body)

    def test_a_warning_that_was_there_before_the_engine_connected_is_found(self):
        async def body(w):
            w.chromium.show('T2', host='example.test', announce=False)
            await w.ctl.certs.rescan()
            self.assertEqual(w.ctl.certs.showing(), ['T2'])
        self.world(body)


# ======================================================================================================
# browser_cert_accept
# ======================================================================================================

class AcceptToolTests(CertCase):
    def call(self, w, session, **args):
        return w.ctl.certs.tool(session, {'tab': 'T1', **args})

    def test_an_agent_accepts_a_private_hosts_certificate_for_its_account_and_the_page_opens(self):
        for kind in ('orca_agent', 'coding_worker', 'hermes'):
            with self.subTest(kind):
                async def body(w):
                    w.chromium.show('T1', announce=False)
                    agent = w.session(kind)
                    agent.label = 'nas task'
                    out = await self.call(w, agent, task_label='open the NAS admin page')
                    account = w.vault.held('/lan/nas/admin/', PROD)['record']
                    self.assertEqual(out['host'], LAN)
                    self.assertEqual(out['sha256'], LEAF)
                    self.assertEqual(out['account'], {'alias': PROD, 'id': account['id'], 'label': account['label'],
                                                      'path': '/lan/nas/admin/'})
                    self.assertEqual((out['accepted'], out['proceeded'], out['page_shown']), ('added', True, True))
                    stored = w.vault.ledger[account['id']][(LAN, LEAF)]
                    self.assertEqual(stored, {'error': ERROR, 'on_behalf': kind, 'label': 'open the NAS admin page'})
                    accept = next(c for c in w.vault.calls if c['operation'] == 'pm.cert')
                    self.assertEqual(ce_pm_api.principal(ce_pm_api.MODE_CONTROLLER,
                                                         '0::/ce.slice/ce-browser.slice/ce-browser-controller.service',
                                                         accept['on_behalf']), 'controller')
                    self.assertEqual(w.vault.windows, [('open', LAN), ('close', LAN)])
                    self.assertNotIn(PASSWORD, json.dumps(out))
                    # Again: the exception exists, and the page is shown already.
                    w.chromium.show('T1', announce=False)
                    again = await self.call(w, agent)
                    self.assertEqual(again['accepted'], 'exists')
                self.world(body)

    def test_refusals_come_before_anything_is_recorded(self):
        async def body(w):
            agent = w.session('orca_agent')
            with self.assertRaises(Refused) as caught:
                await self.call(w, agent)
            self.assertEqual(caught.exception.code, 'no_certificate_interstitial')
            w.chromium.show('T1', host='example.test', announce=False)
            with self.assertRaises(Refused) as caught:
                await self.call(w, agent)
            self.assertEqual(caught.exception.code, 'public_host')
            self.assertEqual([c for c in w.vault.calls if c['operation'].startswith('pm.')], [],
                             'a public host is refused before the vault is asked')
            w.chromium.show('T1', host='192.168.99.30', announce=False)
            with self.assertRaises(Refused) as caught:
                await self.call(w, agent)
            self.assertEqual(caught.exception.code, 'no_account')
            self.assertIn('secrets account add', str(caught.exception))
            w.chromium.show('T1', host=LAN, leaf=None, announce=False)
            with self.assertRaises(Refused) as caught:
                await self.call(w, agent)
            self.assertEqual(caught.exception.code, 'certificate_unknown')
            for args in ({'tab': 3}, {'account': 'nope'}, {'source': 'owner'}):
                with self.subTest(args), self.assertRaises(Refused) as caught:
                    await w.ctl.certs.tool(agent, {'tab': 'T1', **args})
                self.assertEqual(caught.exception.code, 'invalid')
            with self.assertRaises(Refused) as caught:
                await self.call(w, w.session('relay'))
            self.assertEqual(caught.exception.code, 'not_allowed', 'only the principals that drive the browser')
            self.nothing_written(self, w)
        self.world(body)

    def test_several_accounts_need_one_named(self):
        accounts = ((PROD, '/lan/nas/admin/', (LAN_HTTPS,)), (PROD, '/lan/nas/backup/', ('http://192.168.99.20:8080',)))

        async def body(w):
            w.chromium.show('T1', announce=False)
            agent = w.session('orca_agent')
            with self.assertRaises(Refused) as caught:
                await self.call(w, agent)
            self.assertEqual(caught.exception.code, 'ambiguous_account')
            self.assertEqual(sorted(c['path'] for c in caught.exception.details['candidates']),
                             ['/lan/nas/admin/', '/lan/nas/backup/'])
            out = await self.call(w, agent, account='/lan/nas/backup/')
            self.assertEqual(out['account']['path'], '/lan/nas/backup/')
        self.world(body, accounts=accounts)

    def test_the_tool_is_offered_with_its_schema(self):
        spec = next(t for t in policy.CE_TOOLS if t['name'] == 'browser_cert_accept')
        self.assertEqual(spec['inputSchema']['required'], ['tab'])
        self.assertEqual(set(spec['inputSchema']['properties']), {'tab', 'account', 'task_label'})
        self.assertLessEqual(len(spec['description']), 220)
        self.assertNotIn('browser_cert_accept', policy.ALWAYS)


class AddressRefusalTests(CertCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(server, 'Desktop', side_effect=lambda cfg: FakeDesktop()))

    def test_accept_passes_broker_resolution_refusals_with_clear_words(self):
        for code, phrase in (('address_public', 'public address'), ('address_unknown', 'could not resolve')):
            with self.subTest(code=code):
                async def body(w):
                    w.chromium.show('T1', host=NAS, announce=False)
                    w.vault.fail['pm.cert:accept'] = code
                    with self.assertRaises(Refused) as caught:
                        await w.ctl.certs.tool(w.session('orca_agent'), {'tab': 'T1'})
                    self.assertEqual(caught.exception.code, code)
                    self.assertIn(phrase, str(caught.exception))
                    self.assertFalse(w.chromium.proceeded)
                    self.assertFalse(w.vault.windows)
                self.world(body, accounts=((PROD, '/lan/nas/admin/', ('https://nas.lan',)),))

    def test_reapply_passes_address_refusals_with_clear_words_without_reload(self):
        for code, phrase in (('address_public', 'public address'), ('address_unknown', 'could not resolve')):
            with self.subTest(code=code):
                async def body(w):
                    self.accept(w, host=NAS)
                    w.chromium.show('T1', host=NAS, announce=False)
                    w.vault.fail['pm.cert_window:open'] = code
                    result = await w.ctl.certs.apply('T1', NAS, LEAF, on_behalf='controller')
                    self.assertFalse(result['proceeded'])
                    self.assertEqual(result['why'], code)
                    self.assertIn(phrase, result['message'])
                    self.assertFalse(w.chromium.proceeded)
                    self.assertFalse(w.chromium.reloads)
                    self.assertEqual(w.vault.windows, [('close', NAS)])
                    events = [e for e in w.ctl.control.events.items if e['kind'] == 'certificate']
                    self.assertEqual(events[-1]['why'], code)
                    self.assertIn(phrase, events[-1]['message'])
                self.world(body, accounts=((PROD, '/lan/nas/admin/', ('https://nas.lan',)),))

    def test_automatic_reapply_reports_the_broker_address_refusal(self):
        async def body(w):
            self.accept(w, host=NAS)
            w.vault.fail['pm.cert_window:open'] = 'address_public'
            w.chromium.show('T1', host=NAS)
            await w.until(lambda: any(e['kind'] == 'certificate' and e.get('change') == 'not_applied'
                                     for e in w.ctl.control.events.items))
            event = next(e for e in w.ctl.control.events.items if e.get('change') == 'not_applied')
            self.assertEqual(event['why'], 'address_public')
            self.assertIn('public address', event['message'])
            self.assertFalse(w.chromium.proceeded)
        self.world(body, accounts=((PROD, '/lan/nas/admin/', ('https://nas.lan',)),))


# ======================================================================================================
# A login on a page loaded through an exception: a private address, as plain http
# ======================================================================================================

class ExceptedFillTests(CertCase):
    def test_the_rule(self):
        base = {'origin': LAN_HTTPS, 'certificate_error': True}
        self.assertIsNone(login.lan_refusal(dict(base, remote_address='192.168.99.20'), PROD))
        self.assertIsNone(login.lan_refusal(dict(base, remote_address='[fd00::5]', origin='https://[fd00::5]'), PROD))
        self.assertEqual(login.lan_refusal(dict(base, remote_address=None), PROD).signal, 'address_unknown')
        self.assertEqual(login.lan_refusal(dict(base, remote_address='203.0.113.9'), PROD).signal, 'address_public')
        public = login.lan_refusal({'origin': 'https://example.test', 'certificate_error': True,
                                    'remote_address': '192.168.99.20'}, PROD)
        self.assertEqual(public.signal, 'address_public', 'a public host never fills through a certificate error')
        # B4 deliberately changes the old expectation: unknown private HTTPS must reload, never ordinary HTTPS.
        self.assertIsNone(login.lan_refusal(dict(base, certificate_error=False, remote_address=None), PROD))
        self.assertEqual(login.lan_refusal(dict(base, certificate_error=None), PROD).signal, 'certificate_unknown')
        self.assertIsNone(login.lan_refusal({'origin': 'https://example.test', 'certificate_error': None}, PROD))
        # The dev loopback exemption is for plain http only.
        self.assertEqual(login.lan_refusal({'origin': 'https://localhost:8443', 'certificate_error': True,
                                            'remote_address': '127.0.0.1'}, login.DEV_ALIAS).signal, 'address_public')

    def test_browser_login_fills_an_excepted_page_only_at_a_private_address(self):
        for address, outcome in (('192.168.99.20', 'success'), ('203.0.113.9', 'refused'), (None, 'refused')):
            with self.subTest(address=address):
                async def body(w):
                    self.accept(w)
                    w.site.pages['nas-https'] = {'origin': LAN_HTTPS, 'address': address,
                                                 'fields': [field(180, 'username'), field(181, 'password')],
                                                 'submit': lambda site, tab, node: correct(site, tab, node, ok='nas-https-home')}
                    w.site.pages['nas-https-home'] = {'origin': LAN_HTTPS, 'fields': [], 'signals': {'signed_in': True}}
                    w.site.tabs['T1'].page = 'nas-https'

                    def fields(params):
                        tab = w.site.tabs[params['target_id']]
                        out = w.site._fields(tab)
                        for f in out:
                            f['certificate_error'] = True
                            f['certificate_state'] = 'error'
                            f['leaf_sha256'] = LEAF
                        return {'target_id': tab.target, 'loader_id': tab.loader, 'origin': w.site.pages[tab.page]['origin'],
                                'fields': out, 'signals': {'error_count': tab.errors, 'captcha': False, 'passkey': False,
                                                           'device_approval': False, 'signed_in': False, 'ready': True,
                                                           **w.site.pages[tab.page].get('signals', {})}}
                    w.site.hooks['page.login_fields'] = fields
                    result = await w.login(w.session('orca_agent'), tab='T1', task_label='nas',
                                           account='/lan/nas/admin/')
                    self.assertEqual(result['outcome'], outcome, result)
                    if outcome == 'refused':
                        self.assertEqual(result['signal'], 'address_public' if address else 'address_unknown')
                        self.assertEqual(w.filled(), [])
                    w.nowhere(self, PASSWORD)
                self.world(body)


class CertificateCredentialTests(CertCase):
    """B3/B4: the background guard is never the authorization for an agent or the owner's panel."""

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(server, 'Desktop', side_effect=lambda cfg: FakeDesktop()))

    def prepare(self, w, *, error=True, leaf=LEAF, state='error', origin=LAN_HTTPS, address=LAN):
        w.site.pages['cert-login'] = {'origin': origin, 'address': address,
                                     'fields': [field(180, 'username'), field(181, 'password')],
                                     'submit': lambda site, tab, node: correct(site, tab, node, ok='cert-home')}
        w.site.pages['cert-home'] = {'origin': origin, 'fields': [], 'signals': {'signed_in': True}}
        w.site.go(w.site.tabs['T1'], 'cert-login')

        def fields(params):
            tab = w.site.tabs[params['target_id']]
            out = w.site._fields(tab)
            for f in out:
                f.update(certificate_error=error, certificate_state=state, leaf_sha256=leaf)
            return {'target_id': tab.target, 'loader_id': tab.loader, 'origin': origin, 'fields': out,
                    'signals': {'ready': True, 'signed_in': tab.page == 'cert-home'}}
        w.site.hooks['page.login_fields'] = fields

    async def fill_as(self, w, mode):
        if mode == 'agent':
            result = await w.login(w.session('orca_agent'), tab='T1', account='/lan/nas/admin/', task_label='certificate test')
            return result['signal'] if result['outcome'] == 'refused' else result['outcome']
        w.ctl.control.takeover('owner_ui')
        account = w.vault.held('/lan/nas/admin/', PROD)['record']['id']
        try:
            await w.ctl.owner_fill.fill('T1', account, w.ctl.control.epoch, w.site.tabs['T1'].loader)
        except Refused as r:
            return r.code
        return 'success'

    def test_unaccepted_cert_fill_before_guard_is_refused_for_agent_and_owner(self):
        for mode in ('agent', 'owner'):
            with self.subTest(mode=mode):
                async def body(w):
                    self.prepare(w)
                    entered, release = asyncio.Event(), asyncio.Event()
                    original = w.ctl.certs.check

                    async def check(host, leaf, principal, label=None):
                        if label == certs.GUARD_LABEL:
                            entered.set()
                            await release.wait()
                            return False
                        return await original(host, leaf, principal, label)

                    w.ctl.certs.check = check
                    guard = asyncio.create_task(w.ctl.certs.guard({'target_id': 'T1', 'host': LAN,
                        'frame_id': 'T1', 'main_frame': True, 'loader_id': w.site.tabs['T1'].loader,
                        'remote_address': LAN, 'leaf_sha256': LEAF}))
                    await entered.wait()
                    try:
                        result = await self.fill_as(w, mode)
                        self.assertEqual(result, 'certificate_unaccepted')
                        self.assertFalse(guard.done(), 'the guard has not yet answered')
                        self.assertEqual(len(w.site.fills), 0, 'no credential was sent before the guard')
                    finally:
                        release.set()
                        await guard
                    self.assertEqual(w.chromium.closed, ['T1'])
                self.world(body)

    def test_unknown_cert_after_reattach_fill_is_refused_for_agent_and_owner(self):
        for mode in ('agent', 'owner'):
            with self.subTest(mode=mode):
                async def body(w):
                    self.prepare(w, origin='https://nas.lan', error=None, state='unknown', leaf=None, address=None)
                    self.assertEqual(await self.fill_as(w, mode), 'certificate_unknown')
                    self.assertEqual(len(w.site.fills), 0)
                self.world(body, accounts=((PROD, '/lan/nas/admin/', ('https://nas.lan',)),))

    def test_pending_missing_leaf_and_failed_ledger_checks_never_fill(self):
        for mode in ('agent', 'owner'):
            for state, leaf, fail, expected in (('pending', None, None, 'certificate_pending'),
                    ('error', None, None, 'certificate_unaccepted'),
                    ('error', LEAF, 'unavailable', 'certificate_unaccepted')):
                with self.subTest(mode=mode, state=state, failed_lookup=leaf is None, broker_failed=bool(fail)):
                    async def body(w):
                        self.prepare(w, state=state, leaf=leaf)
                        self.accept(w)
                        if fail:
                            w.vault.fail['pm.cert_check'] = fail
                        self.assertEqual(await self.fill_as(w, mode), expected)
                        self.assertEqual(len(w.site.fills), 0)
                    self.world(body)

    def test_each_credential_requires_a_fresh_acceptance_even_after_the_first_fill(self):
        for mode in ('agent', 'owner'):
            with self.subTest(mode=mode):
                async def body(w):
                    self.prepare(w)
                    self.accept(w)

                    def revoke_after_first_fill(params):
                        w.vault.ledger.clear()
                        return None             # the fake engine still performs this first fill

                    w.site.hooks['page.fill_secret'] = revoke_after_first_fill
                    self.assertEqual(await self.fill_as(w, mode), 'certificate_unaccepted')
                    self.assertEqual(len(w.site.fills), 1, 'the password never follows the first credential')
                    checks = [c for c in w.vault.calls if c['operation'] == 'pm.cert_check']
                    self.assertGreaterEqual(len(checks), 2)
                self.world(body)

    def test_a_current_accepted_leaf_is_carried_to_every_agent_and_owner_fill(self):
        for mode in ('agent', 'owner'):
            with self.subTest(mode=mode):
                async def body(w):
                    self.prepare(w)
                    self.accept(w)
                    expectations = []

                    def filled(params):
                        expectations.append({k: params[k] for k in ('frame_id', 'loader_id', 'certificate')})
                    w.site.hooks['page.fill_secret'] = filled
                    loader = w.site.tabs['T1'].loader
                    self.assertEqual(await self.fill_as(w, mode), 'success')
                    self.assertEqual(len(expectations), 2)
                    self.assertTrue(all(p == {'frame_id': 'T1', 'loader_id': loader,
                                              'certificate': {'host': LAN, 'sha256': LEAF}} for p in expectations))
                self.world(body)

    def test_unknown_public_https_keeps_the_existing_rule(self):
        for mode in ('agent', 'owner'):
            with self.subTest(mode=mode):
                async def body(w):
                    self.prepare(w, origin='https://example.test', error=None, state='unknown', leaf=None, address=None)
                    self.assertEqual(await self.fill_as(w, mode), 'success')
                    self.assertEqual(len(w.site.fills), 2)
                self.world(body, accounts=((PROD, '/lan/nas/admin/', ('https://example.test',)),))

    def test_an_unaccepted_code_document_is_refused_before_totp_generation(self):
        async def body(w):
            self.prepare(w)
            w.site.pages['cert-login']['fields'] = [field(181, 'code')]
            held = w.vault.held('/lan/nas/admin/', PROD)
            held['record']['totp_auto'], held['totp'] = True, True
            self.assertEqual(await self.fill_as(w, 'agent'), 'certificate_unaccepted')
            self.assertEqual(len(w.site.fills), 0)
            self.assertFalse(any(c['operation'] == 'pm.totp' for c in w.vault.calls))
        self.world(body)

    def test_a_reconnect_rescans_loaded_documents_as_well_as_interstitials(self):
        async def body(w):
            def documents(params):
                return {'documents': [{'target_id': params['target_id'], 'frame_id': 'SUBFRAME', 'main_frame': False,
                    'host': LAN, 'loader_id': 'L-REATTACH', 'remote_address': LAN,
                    'certificate_error': True, 'certificate_state': 'error', 'leaf_sha256': LEAF}]}
            w.site.hooks['page.certificate_documents'] = documents
            await w.ctl.certs.rescan()
            await w.until(lambda: len(w.chromium.closed) == 2)
            self.assertEqual(sorted(w.chromium.closed), ['T1', 'T2'])
            self.assertTrue(all(c['frame'] == 'subframe' for c in w.ctl.certs.closed))
        self.world(body)


if __name__ == '__main__':
    unittest.main()
