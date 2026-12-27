"""The viewer panel's two server reads for #530, mocked: which tab is in front (/api/fill/tabs `active`) and an
account's live TOTP code (/api/pm/code) that never carries the seed.

The code is read end to end through the real pieces: the private UI (om_browser_ui.serve on a Unix socket in a
temporary folder, test_browser_ui's harness: Tailscale headers, a session and its CSRF token), the controller's
facade (om_browser_ctl.facade.UiFacade) and broker client, and the real broker (om_secrets_broker.handle and
om_password_manager on test_pm_store's temporary local store). The tab check drives fill.OwnerFill with a scripted
engine. Nothing of this machine is read: sockets, folders and the store are in the test folder.

What must hold: no answer of /api/pm/code (a code, a refusal, a malformed request) and no log line, journal entry,
audit entry or exception text holds the seed; an unknown account and an account without TOTP are refused with their
own codes, never with an empty code; the route is guarded exactly as /api/pm/value; the code is totp_code's for the
stored seed at the clock, with the seconds left in its period. /api/fill/tabs marks the one visible tab active, and
none when the engine cannot tell.
"""
import asyncio
import json
import sys
import time
import types
import unittest
import uuid
from unittest.mock import patch

import support  # noqa: F401  (kit/lib on the path; owner guard)
import om_password_manager as pm
from om_browser_ctl import fill
from om_browser_ctl.control import Refused
from om_browser_ctl.engine import EngineError, EngineUnavailable
from om_browser_ctl.facade import UiFacade
from test_password_manager import fake_pyotp
import test_browser_ui as U
import test_pm_store as PS

#: A fixture seed (base32, as the store keeps one); the leak checks look for it everywhere.
SEED = 'JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP'
WITH_TOTP = '/web/example-test/user1/'
WITHOUT_TOTP = '/web/example-test/user2/'
UNKNOWN_PATH = '/web/example-test/nobody/'
UNKNOWN_ID = str(uuid.uuid4())
#: A fixed clock one second into a 30-second period.
T0 = 1_790_000_011.0 - 1_790_000_011.0 % 30 + 1
#: SEED's RFC 6238 codes (SHA-1, six digits, 30 s) in T0's period and the next one: fixed, never computed here.
CODE_AT_T0, CODE_NEXT = '238994', '681112'


def without_host_clock_and_pyotp(case):
    """The stand-in pyotp (the hosted tests declare no python-pyotp) and a synchronized clock (never this machine's)."""
    case.enterContext(patch.dict(sys.modules, {'pyotp': fake_pyotp()}))
    case.enterContext(patch.object(pm, 'clock_synchronized', return_value=True))


def frames_hold(error, value):
    """Whether a local of pm_code's frame in `error`'s traceback still holds `value`."""
    tb = error.__traceback__
    while tb is not None:
        frame = tb.tb_frame
        if frame.f_code.co_name == 'pm_code' and any(v == value for v in frame.f_locals.values()):
            return True
        tb = tb.tb_next
    return False


class CodeRoute(U.Harness, PS.StoreCase):
    """The real UI, the real facade and the real broker on a temporary store."""

    async def asyncSetUp(self):
        self.journal = []
        without_host_clock_and_pyotp(self)
        with_totp = self.seed(PS.new_account(WITH_TOTP, seed=SEED),
                              PS.new_account(WITHOUT_TOTP, username='user2', seed=None))
        self.with_id = with_totp['id']
        self.without_id = next(a['id'] for a in self.body()['partitions']['prod']['accounts'].values()
                               if a['path'] == WITHOUT_TOTP)
        await super().asyncSetUp()

    def make_facade(self):
        ctl = types.SimpleNamespace(config=types.SimpleNamespace(downloads=self.downloads), broker=None,
                                    journal=lambda **entry: self.journal.append(entry),
                                    control=types.SimpleNamespace(epoch=3))
        return UiFacade(ctl, broker=lambda request: PS.StoreCase.call(self, 'owner_ui', request))

    async def code(self, account, **kw):
        cookie, csrf = await self.session()
        return await self.api('POST', '/api/pm/code', {'account': account}, cookie=cookie, csrf=csrf, **kw)

    def assert_no_seed(self, *blobs):
        for blob in blobs:
            text = blob if isinstance(blob, str) else blob.decode('utf-8', 'replace') if isinstance(blob, bytes) \
                else json.dumps(blob)
            self.assertNotIn(SEED, text)

    async def raw_code(self, doc):
        cookie, csrf = await self.session()
        body = json.dumps(doc).encode()
        return await self.call('POST', '/api/pm/code', cookie=cookie, csrf=csrf, origin=U.ORIGIN, body=body,
                               content_type='application/json')

    async def test_no_answer_ever_holds_the_seed(self):
        with patch.object(pm, '_wall', return_value=T0):
            for doc in ({'account': WITH_TOTP}, {'account': self.with_id}, {'account': WITHOUT_TOTP},
                        {'account': self.without_id}, {'account': UNKNOWN_PATH}, {'account': UNKNOWN_ID},
                        {'account': 'not an account'}, {'account': WITH_TOTP, 'field': 'TOTP_SEED'}, {},
                        {'account': WITH_TOTP, 'seed': SEED}):
                with self.subTest(doc=doc):
                    status, headers, raw = await self.raw_code(doc)
                    self.assert_no_seed(raw, json.dumps(headers))
        self.assert_no_seed(*self.log.lines, self.journal, self.audit(), self.state_files())

    async def test_the_code_is_totp_codes_for_the_stored_seed_and_counts_down(self):
        for account in (WITH_TOTP, self.with_id):
            for offset, left in ((0, 29), (10, 19), (20, 9)):
                with self.subTest(account=account, offset=offset), patch.object(pm, '_wall', return_value=T0 + offset):
                    status, headers, doc = await self.code(account)
                    self.assertEqual((status, doc), (200, {'ok': True, 'code': CODE_AT_T0, 'remaining': left,
                                                           'period': 30}))
                    self.assertEqual(headers['cache-control'], ['no-store'])
                    self.assertRegex(doc['code'], r'\A[0-9]{6}\Z')
        # The next period has the next code.
        with patch.object(pm, '_wall', return_value=T0 + 30):
            self.assertEqual((await self.code(WITH_TOTP))[2]['code'], CODE_NEXT)

    async def test_an_unsynchronized_clock_is_refused_before_the_seed_is_read(self):
        asked = len(self.answers)
        with patch.object(pm, 'clock_synchronized', return_value=False), patch.object(pm, '_wall', return_value=T0):
            status, _, doc = await self.code(WITH_TOTP)
        self.assertEqual((status, doc), (409, {'ok': False, 'code': 'clock_unsynchronized'}))
        self.assertEqual(len(self.answers), asked, 'no broker call: the seed is never read')
        self.assertEqual([e for e in self.audit() if e.get('op') == 'pm.get'], [])
        self.assertEqual(self.journal, [])

    async def test_a_computation_error_naming_the_seed_leaks_it_nowhere(self):
        raised = []
        facade_code = self.facade.pm_code

        async def pm_code(account):
            try:
                return await facade_code(account)
            except Exception as e:
                raised.append(e)
                raise
        self.facade.pm_code = pm_code
        with patch.object(pm, 'totp_code', side_effect=RuntimeError('cannot use the seed ' + SEED)):
            status, headers, raw = await self.raw_code({'account': WITH_TOTP})
        self.assertEqual((status, json.loads(raw)), (409, {'ok': False, 'code': 'failed'}))
        [error] = raised
        self.assertIsInstance(error, Refused)
        self.assertIsNone(error.__cause__)
        self.assert_no_seed(raw, json.dumps(headers), *self.log.lines, self.journal, self.audit(), self.state_files(),
                            str(error), repr(error), repr(error.__context__), repr(error.__cause__))
        self.assertFalse(frames_hold(error, SEED), 'the refusal keeps no seed in its frames')

    async def test_unknown_and_no_totp_accounts_are_refused_with_their_own_codes(self):
        for account, code in ((UNKNOWN_PATH, 'unknown_account'), (UNKNOWN_ID, 'unknown_account'),
                              (WITHOUT_TOTP, 'no_totp'), (self.without_id, 'no_totp')):
            with self.subTest(account=account):
                status, _, doc = await self.code(account)
                self.assertEqual((status, doc), (409, {'ok': False, 'code': code}), 'a refusal, never an empty code')
        for doc in ({'account': 'not an account'}, {}, {'account': WITH_TOTP, 'field': 'TOTP_SEED'}):
            with self.subTest(doc=doc):
                self.assertEqual((await self.raw_code(doc))[0], 400)

    async def test_the_read_is_audited_as_the_owners_seed_read_labelled_as_a_code(self):
        with patch.object(pm, '_wall', return_value=T0):
            await self.code(WITH_TOTP)
        reads = [e for e in self.audit() if e.get('op') == 'pm.get']
        self.assertEqual([(e['principal'], e['outcome'], e.get('action'), e.get('label'), e.get('account'))
                          for e in reads], [('owner_ui', 'ok', 'TOTP_SEED', 'totp_code', self.with_id)])
        self.assertEqual([(e['op'], e['principal'], e['outcome'], e.get('detail')) for e in self.journal],
                         [('pm.get', 'owner_ui', 'ok', 'TOTP_CODE')])

    async def test_the_route_is_guarded_exactly_as_the_value_read(self):
        cookie, csrf = await self.session()
        denials = {'no csrf': dict(csrf=None), 'wrong csrf': dict(csrf=csrf[:-2] + 'xx'),
                   'no session': dict(cookie=None), 'forged session': dict(cookie='__Host-om-browser=forged'),
                   'no origin': dict(origin=None),
                   'other origin': dict(origin='https://evil.example'), 'other login': dict(login='other@example.com')}
        asked = len(self.answers)
        for name, denial in denials.items():
            with self.subTest(denial=name):
                auth = {'cookie': cookie, 'csrf': csrf, **{k: v for k, v in denial.items() if k in ('cookie', 'csrf')}}
                extra = {k: v for k, v in denial.items() if k not in ('cookie', 'csrf')}
                value = await self.api('POST', '/api/pm/value', {'account': WITH_TOTP, 'field': 'TOTP_SEED'}, **auth,
                                       **extra)
                code = await self.api('POST', '/api/pm/code', {'account': WITH_TOTP}, **auth, **extra)
                self.assertEqual(code[0], value[0])
                self.assertEqual(code[0], 403)
                self.assert_no_seed(code[2], value[2])
        self.assertEqual(len(self.answers), asked, 'a refused request never reaches the broker')
        self.assertEqual((await self.api('GET', '/api/pm/code', cookie=cookie, csrf=csrf))[0], 405)


class FacadeCode(PS.StoreCase):
    """UiFacade.pm_code over the real broker: the refusals and exceptions carry no seed."""

    def setUp(self):
        super().setUp()
        self.journal = []
        without_host_clock_and_pyotp(self)
        self.seed(PS.new_account(WITH_TOTP, seed=SEED), PS.new_account(WITHOUT_TOTP, username='user2', seed=None))
        ctl = types.SimpleNamespace(config=types.SimpleNamespace(downloads=self.base), broker=None,
                                    journal=lambda **entry: self.journal.append(entry),
                                    control=types.SimpleNamespace(epoch=3))
        self.f = UiFacade(ctl, broker=lambda request: PS.StoreCase.call(self, 'owner_ui', request))

    def refusal(self, account):
        with self.assertRaises(Refused) as caught:
            asyncio.run(self.f.pm_code(account))
        error = caught.exception
        self.assertNotIn(SEED, str(error) + repr(error.__context__) + repr(error.__cause__))
        return error.code

    def test_refusals(self):
        self.assertEqual(self.refusal(UNKNOWN_PATH), 'unknown_account')
        self.assertEqual(self.refusal(WITHOUT_TOTP), 'no_totp')
        self.assertEqual(self.refusal('DEMO_TOTP_SEED'), 'invalid')
        with patch.object(pm, 'totp_code', side_effect=pm.s.Coded('malformed', 'The stored seed could not be used.')):
            self.assertEqual(self.refusal(WITH_TOTP), 'malformed')
        self.assertNotIn(SEED, json.dumps(self.journal))

    def test_the_answer_is_the_code_only(self):
        with patch.object(pm, '_wall', return_value=T0):
            got = asyncio.run(self.f.pm_code(WITH_TOTP))
        self.assertEqual(got, {'code': CODE_AT_T0, 'remaining': 29, 'period': 30})

    def test_an_unsynchronized_clock_is_refused_without_reading_the_seed(self):
        with patch.object(pm, 'clock_synchronized', return_value=False), \
                patch.object(self.f, '_pm', side_effect=AssertionError('the broker was asked')) as asked:
            self.assertEqual(self.refusal(WITH_TOTP), 'clock_unsynchronized')
        asked.assert_not_called()
        self.assertEqual([e for e in self.audit() if e.get('op') == 'pm.get'], [])

    def test_a_cancelled_computation_drops_the_seed_and_stays_cancelled(self):
        async def run():
            started = asyncio.Event()
            real = asyncio.to_thread

            async def to_thread(fn, *args, **kw):
                if fn is not pm.totp_code:
                    return await real(fn, *args, **kw)    # the broker client's own call
                started.set()
                await asyncio.Event().wait()             # the computation never ends: only cancellation does
            caught = []

            async def code():
                try:
                    return await self.f.pm_code(WITH_TOTP)
                except asyncio.CancelledError as e:   # this one went through pm_code's frame: look while it is held
                    caught.append(frames_hold(e, SEED))
                    raise
            with patch('om_browser_ctl.facade.asyncio.to_thread', to_thread):
                task = asyncio.ensure_future(code())
                await started.wait()
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            return caught
        self.assertEqual(asyncio.run(run()), [False], 'a cancelled read keeps no seed')


# ---------- which tab is in front ----------

class FakeEngine:
    """engine.call for cdp.send Runtime.evaluate: each tab's document.visibilityState, a whole answer, an error to
    raise or an async function of (params, timeout) to await."""

    def __init__(self, states):
        self.states, self.calls = states, []
        self.running = self.most = 0

    async def call(self, method, params, timeout=None):
        self.calls.append((method, params, timeout))
        if method != 'cdp.send':
            raise AssertionError('unexpected engine method ' + method)
        state = self.states.get(params['target'])
        self.running += 1
        self.most = max(self.most, self.running)
        try:
            if callable(state):
                state = await state(params, timeout)
            await asyncio.sleep(0)
        finally:
            self.running -= 1
        if isinstance(state, BaseException):
            raise state
        return {'result': {'result': {'type': 'string', 'value': state}}} if isinstance(state, str) else state


def owner_fill(states, tabs=('T1', 'T2', 'T3')):
    targets = {t: {'url_origin': 'https://' + t.lower() + '.test', 'title': t} for t in tabs}
    targets.update({'X1': {'url_origin': 'chrome-extension://abc', 'title': 'ext', 'extension': True},
                    'R1': {'url_origin': 'https://r.test', 'title': 'reserved', 'reserved': True}})
    ctl = types.SimpleNamespace(targets=targets, engine=FakeEngine(states))
    return fill.OwnerFill(ctl), ctl.engine


def gone():
    return EngineError(-32001, 'target_gone', {'refusal': 'target_gone'})


#: What the tab list asks each page: a comparison made in the page, so only a short string comes back.
IN_PAGE = ("(() => { const v = document.visibilityState; "
           "return v === 'visible' ? 'visible' : v === 'hidden' ? 'hidden' : 'other'; })()")


class ActiveTab(unittest.IsolatedAsyncioTestCase):
    def active(self, tabs):
        return {t['tab']: t['active'] for t in tabs}

    async def test_exactly_the_visible_tab_is_active(self):
        ownerfill, engine = owner_fill({'T1': 'hidden', 'T2': 'visible', 'T3': 'hidden'})
        tabs = await ownerfill.tabs()
        self.assertEqual(self.active(tabs), {'T1': False, 'T2': True, 'T3': False})
        self.assertEqual([(t['tab'], t['origin'], t['title']) for t in tabs],
                         [('T1', 'https://t1.test', 'T1'), ('T2', 'https://t2.test', 'T2'),
                          ('T3', 'https://t3.test', 'T3')])
        self.assertEqual(sorted(p['target'] for _, p, _ in engine.calls), ['T1', 'T2', 'T3'], 'one read per listed tab')
        for method, params, timeout in engine.calls:
            self.assertEqual((method, params['method'], params['params']),
                             ('cdp.send', 'Runtime.evaluate', {'expression': IN_PAGE, 'returnByValue': True}))
            self.assertIsNotNone(timeout)
            self.assertLessEqual(timeout, fill.VISIBILITY_BUDGET)
            self.assertEqual(type(params['timeout_ms']), int, 'the engine is told the budget too (cdpSend: 30 s)')
            self.assertTrue(0 < params['timeout_ms'] <= fill.VISIBILITY_BUDGET * 1000)

    async def test_no_tab_is_active_when_the_engine_cannot_tell(self):
        for states in ({'T1': EngineUnavailable('disconnected'), 'T2': TimeoutError(), 'T3': EngineError(-32001, 'x')},
                       {'T1': {'result': {}}, 'T2': None, 'T3': 'prerender'},
                       {'T1': 'visible', 'T2': 'visible', 'T3': 'hidden'},
                       {'T1': 'hidden', 'T2': 'hidden', 'T3': 'hidden'}):
            with self.subTest(states=states):
                ownerfill, _ = owner_fill(states)
                tabs = await ownerfill.tabs()
                self.assertEqual(self.active(tabs), {'T1': False, 'T2': False, 'T3': False})

    async def test_an_unknown_tab_could_be_the_visible_one(self):
        for unknown in (TimeoutError(), EngineUnavailable('disconnected', sent=True), EngineError(-32002, 'failed'),
                        RuntimeError('unexpected'), 'other', {'result': {'result': {'type': 'object',
                                                                                   'value': {'big': 'x' * 100}}}}):
            with self.subTest(unknown=unknown):
                ownerfill, _ = owner_fill({'T1': unknown, 'T2': 'hidden', 'T3': 'visible'})
                tabs = await ownerfill.tabs()
                self.assertEqual(self.active(tabs), {'T1': False, 'T2': False, 'T3': False}, 'unknown is not hidden')

    async def test_a_page_exception_is_unknown(self):
        thrown = {'result': {'result': {'type': 'string', 'value': 'visible'},
                             'exceptionDetails': {'exceptionId': 1, 'text': 'Uncaught'}}}
        ownerfill, _ = owner_fill({'T1': thrown, 'T2': 'hidden', 'T3': 'hidden'})
        self.assertEqual(self.active(await ownerfill.tabs()), {'T1': False, 'T2': False, 'T3': False})
        ownerfill, _ = owner_fill({'T1': thrown, 'T2': 'hidden', 'T3': 'visible'})
        self.assertEqual(self.active(await ownerfill.tabs()), {'T1': False, 'T2': False, 'T3': False})

    async def test_a_failed_read_of_a_still_listed_tab_is_unknown_even_target_gone(self):
        # A detached CDP session also says target_gone while its tab stays listed and may be the one in front.
        ownerfill, _ = owner_fill({'T1': gone(), 'T2': 'hidden', 'T3': 'visible'})
        self.assertEqual(self.active(await ownerfill.tabs()), {'T1': False, 'T2': False, 'T3': False})

    async def test_a_tab_closed_during_the_read_is_dropped(self):

        async def closes(params, timeout):
            del ownerfill.ctl.targets['T1']           # the tab closed while the engine read it
            return TimeoutError()
        ownerfill, _ = owner_fill({'T1': closes, 'T2': 'hidden', 'T3': 'visible'})
        self.assertEqual(self.active(await ownerfill.tabs()), {'T2': False, 'T3': True})

    async def test_a_timed_out_tab_stays_listed_and_unknown(self):
        ownerfill, _ = owner_fill({'T1': TimeoutError(), 'T2': 'hidden', 'T3': 'visible'})
        self.assertEqual(self.active(await ownerfill.tabs()), {'T1': False, 'T2': False, 'T3': False})

    async def test_at_most_four_reads_at_once(self):
        tabs = ['T%02d' % i for i in range(20)]

        async def slow(params, timeout):
            await asyncio.sleep(0.01)
            return 'visible' if params['target'] == 'T07' else 'hidden'
        ownerfill, engine = owner_fill({t: slow for t in tabs}, tabs)
        got = await ownerfill.tabs()
        self.assertEqual(engine.most, fill.VISIBILITY_CONCURRENCY)
        self.assertEqual(fill.VISIBILITY_CONCURRENCY, 4)
        self.assertEqual(len(engine.calls), 20)
        self.assertEqual([t for t, active in self.active(got).items() if active], ['T07'])

    async def test_one_deadline_for_the_whole_list(self):
        tabs = ['T%02d' % i for i in range(20)]

        async def hangs(params, timeout):
            await asyncio.sleep(3600)                 # ignores its timeout: only the list's deadline ends it
        states = {t: hangs for t in tabs}
        states['T00'] = 'visible'
        ownerfill, engine = owner_fill(states, tabs)
        with patch.object(fill, 'VISIBILITY_BUDGET', 0.2):
            started = time.monotonic()
            got = await ownerfill.tabs()
            took = time.monotonic() - started
        self.assertLess(took, 1.0, 'the listing ends at its deadline')
        self.assertEqual(len(got), 20)
        self.assertEqual(self.active(got), {t: False for t in tabs}, 'unread tabs are unknown: none is active')
        self.assertLessEqual(engine.most, 4)
        self.assertLess(len(engine.calls), 20, 'reads not started by the deadline are never sent')
        for _, params, timeout in engine.calls:
            self.assertLessEqual(timeout, 0.2)
            self.assertLessEqual(params['timeout_ms'], 200)

    async def test_the_fill_still_checks_the_tab_list_without_the_engine(self):
        ownerfill, engine = owner_fill({})
        self.assertEqual(ownerfill._tab('T2'), 'T2')
        with self.assertRaises(Refused):
            ownerfill._tab('X1')
        self.assertEqual(engine.calls, [])


class ActiveTabRoute(U.Harness):
    """/api/fill/tabs keeps `active` as the facade gives it."""

    def make_facade(self):
        facade = super().make_facade()

        async def fill_tabs():
            return [{'tab': 'T1', 'origin': 'https://example.com', 'title': 'Sign in', 'active': True},
                    {'tab': 'T2', 'origin': 'https://example.org', 'title': 'Other', 'active': False}]
        facade.fill_tabs = fill_tabs
        return facade

    async def test_active_reaches_the_panel(self):
        cookie, csrf = await self.session()
        status, _, doc = await self.api('GET', '/api/fill/tabs', cookie=cookie, csrf=csrf)
        self.assertEqual((status, [(t['tab'], t['active']) for t in doc['tabs']]), (200, [('T1', True), ('T2', False)]))



class CodeContract(U.Harness):
    """/api/pm/code passes on only a six-digit code, period 30 and 1 to 30 seconds left; anything else is failed."""

    def make_facade(self):
        facade = super().make_facade()
        self.reply = None

        async def pm_code(account):
            return self.reply
        facade.pm_code = pm_code
        return facade

    async def test_only_the_contracts_shape_is_answered(self):
        cookie, csrf = await self.session()
        for reply in ({'code': '123456', 'remaining': 30, 'period': 30}, {'code': '000001', 'remaining': 1, 'period': 30}):
            with self.subTest(reply=reply):
                self.reply = reply
                status, _, doc = await self.api('POST', '/api/pm/code', {'account': WITH_TOTP}, cookie=cookie, csrf=csrf)
                self.assertEqual((status, doc), (200, {'ok': True, **reply}))
        for reply in ({'code': '123456', 'remaining': 29, 'period': 30, 'seed': 'extra'}, {'code': '1234567', 'remaining': 29, 'period': 30}, {'code': '12345', 'remaining': 29, 'period': 30},
                      {'code': '12345a', 'remaining': 29, 'period': 30}, {'code': 123456, 'remaining': 29, 'period': 30},
                      {'code': '123456', 'remaining': 29, 'period': 60}, {'code': '123456', 'remaining': 29, 'period': 30.0},
                      {'code': '123456', 'remaining': 0, 'period': 30}, {'code': '123456', 'remaining': 31, 'period': 30},
                      {'code': '123456', 'remaining': 45, 'period': 60}, {'code': '123456', 'remaining': True, 'period': 30},
                      {'code': '123456\n', 'remaining': 29, 'period': 30}, {'code': '\u0661' * 6, 'remaining': 29, 'period': 30},
                      {'code': '123456', 'remaining': 29}, None, []):
            with self.subTest(reply=reply):
                self.reply = reply
                status, _, doc = await self.api('POST', '/api/pm/code', {'account': WITH_TOTP}, cookie=cookie, csrf=csrf)
                self.assertEqual((status, doc), (502, {'ok': False, 'code': 'failed'}))


if __name__ == '__main__':
    unittest.main()
