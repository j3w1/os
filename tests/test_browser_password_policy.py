"""PES #186 PoD#1/PoD#2, mocked: real controller dispatch with scripted login, vault and display fixtures.

The policy table runs after each credential flow ends, preserving its existing input lease. No live browser,
controller, vault, display or owner device is used. Engine text masking has its own node integration tests.
"""
import json
import unittest
from unittest.mock import patch

import support  # noqa: F401
from support import ROOT
from om_browser_ctl import policy
from om_browser_ctl.broker import Broker
from om_browser_ctl.control import PASSWORD_AWAY
from test_browser_controller import Clock, Harness, P, Session, fast_engine, payload, refusal
from test_browser_login import A, PASSWORD, PAGES, FakeVault, Site

SCANNED = (
    'kit/lib/om_browser_ctl',
    'kit/lib/om_browser.py',
    'kit/browser/guide.md',
    'kit/browser/extension/PROTOCOL.md',
    'kit/browser/engine/lib',
    'docs/browser/BROWSER.md',
    'docs/browser/BROWSER-UI.md',
)
#: Guides scanned only in their browser section: the level-2 heading that names the browser, up to the next one.
SCANNED_SECTIONS = ('docs/secure/SECURITY.md',)


def browser_section(text: str) -> str:
    lines, inside, out = text.splitlines(), False, []
    for line in lines:
        if line.startswith('## '):
            inside = 'Browser' in line
        if inside:
            out.append(line)
    return '\n'.join(out)


class RemovedPasswordPolicyTests(unittest.TestCase):
    def test_removed_password_state_refusals_events_and_wording_do_not_return(self):
        for root in SCANNED:
            path = ROOT / root
            paths = sorted(path.rglob('*')) if path.is_dir() else [path]
            for source in paths:
                if source.suffix not in ('.py', '.js', '.md'):
                    continue
                with self.subTest(path=str(source.relative_to(ROOT))):
                    text = source.read_text().lower()
                    self.assertNotIn('quarantin', text)
                    self.assertNotIn('credential_tab', text)
        for rel in SCANNED_SECTIONS:
            section = browser_section((ROOT / rel).read_text())
            with self.subTest(path=rel):
                self.assertIn('OM Browser', section)      # the section was found
                self.assertNotIn('quarantin', section.lower())
                self.assertNotIn('credential_tab', section.lower())


class PasswordAccessTests(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, trigger, *, read_tools=True):
        h = Harness()
        with fast_engine():
            ctl = await h.start()
            try:
                agent = await h.agent('orca_agent')
                clock = Clock()
                ctl.control.clock = clock
                ctl.control.last_owner_input = clock.now
                pages = dict(PAGES, retained_login=dict(PAGES['login'], submit='retained_home'),
                             retained_home={'origin': A, 'spa': True, 'fields': [], 'signals': {'signed_in': True}})
                site = Site(pages, {'T1': 'retained_login' if trigger == 'agent_login_fill' else 'login'})
                site.on_event = ctl._engine_event
                vault = FakeVault()
                account = vault.add('/web/example/demo/', [A], label='Demo')
                ctl.broker = Broker(vault.call)
                ctl.targets['T1']['url_origin'] = A
                original = ctl.engine.call
                calls = []

                async def engine_call(method, params=None, **kwargs):
                    calls.append(method)
                    if method == 'ext.sw_logs':
                        return {'entries': [], 'next': 0}
                    if method == 'ext.list':
                        got = await original(method, params, **kwargs)
                        return dict(got, extensions=got['extensions'] + site.extensions)
                    if method in ('page.login_fields', 'page.fill_secret', 'page.submit', 'page.observe',
                                  'page.typed_password', 'page.clear_field', 'page.clear_passwords'):
                        return await site.handle(method, params or {})
                    return await original(method, params, **kwargs)

                with patch.object(ctl.engine, 'call', engine_call):
                    if trigger.startswith('agent_login'):
                        result = payload(await agent.tool('browser_login', {
                            'account': account['id'], 'tab': 'T1', 'task_label': trigger, 'wait_s': 10}))
                        self.assertEqual(result['outcome'], 'success', result)
                        self.assertEqual([step['step'] for step in result['steps']], ['username', 'password', 'submit'])
                        self.assertEqual(len(site.submits), 1)
                        if trigger == 'agent_login_fill':
                            self.assertIn(PASSWORD, site.tabs['T1'].values.values(), 'filled value stays on this document')
                        self.assertIsNone(ctl.control.flow)
                    else:
                        viewer = ctl.control.viewer_open()
                        ctl.control.viewer_report(viewer, 'hello', True, True)
                        ctl.control.takeover('owner_ui')
                        if trigger == 'viewer_fill':
                            look = await ctl.owner_fill.accounts('T1')
                            done = await ctl.owner_fill.fill('T1', account['id'], look['epoch'], look['document'])
                            self.assertFalse(done['submitted'])
                            self.assertIn(PASSWORD, site.tabs['T1'].values.values())
                        elif trigger.startswith('owner_typed'):
                            site.tabs['T1'].typed = True
                            site.tabs['T1'].values[('T1', 11)] = 'Owner-entered fixture value'
                        elif trigger == 'save_offer':
                            made = await ctl.native.handle(Session('native', P('native_host')), {
                                'op': 'native.save_offer',
                                'frame_origin': A, 'username': 'fixture', 'password': 'Offered fixture value',
                                'form_signature': 'form:1'})
                            self.assertTrue(made['ok'], made)
                            self.assertIn(made['offer_id'], ctl.native.offers)
                        before = dict(site.tabs['T1'].values)
                        if trigger == 'owner_typed_automatic':
                            ctl.control.viewer_close(viewer)
                            await h.until(lambda: ctl.control.absence['password'] is True)
                            calls.clear()
                            clock.now += PASSWORD_AWAY
                            ctl.check_presence()
                            await h.until(lambda: ctl.control.mode == 'agents')
                        else:
                            self.assertIsNone(ctl.control.absence, 'a visible viewer starts no absence observation')
                            calls.clear()
                            await ctl.resume('owner_ui')
                        await h.until(lambda: not ctl.control.pending)
                        self.assertEqual(site.tabs['T1'].values, before, 'hand-back preserves page values')
                        self.assertFalse(set(calls) & {'page.clear_field', 'page.clear_passwords', 'page.typed_password'},
                                         'Resume neither empties fields nor starts a password check')
                        if trigger == 'save_offer':
                            self.assertIn(made['offer_id'], ctl.native.offers, 'offer stays open after hand-back')
                    self.assertEqual(ctl.control.mode, 'agents')
                    if not read_tools:
                        return
                    await agent.tool('browser_snapshot')  # refresh the control epoch before page input
                    # Derive the whole page-reading surface from policy, including future additions.
                    names = [name for name, tool in policy.ENGINE_TOOLS.items() if tool.reads_page]
                    self.assertGreater(len(names), 10)
                    for name in names:
                        args = {'function': '() => 1'} if name == 'browser_evaluate' else {}
                        with self.subTest(trigger=trigger, tool=name):
                            self.allowed(await agent.tool(name, args))
                    for name, args in (
                        ('browser_desktop', {'action': 'screenshot'}),
                        ('browser_desktop', {'action': 'windows'}),
                        ('browser_desktop', {'action': 'clipboard_get'}),
                        ('browser_cdp', {'target': 'T1', 'method': 'Runtime.evaluate',
                                         'params': {'expression': 'document.title'}}),
                        ('browser_network_requests', {}),
                        ('browser_network_request', {'index': 1, 'part': 'request-body'}),
                        ('browser_network_request', {'index': 1, 'part': 'request-headers'}),
                        ('browser_network_request', {'index': 1}),
                        ('browser_tabs', {'action': 'list'}),
                    ):
                        with self.subTest(trigger=trigger, tool=name, args=args):
                            self.allowed(await agent.tool(name, args))
                    folder = h.home / 'dev/fixture-extension'
                    folder.mkdir(parents=True)
                    (folder / 'manifest.json').write_text(json.dumps({
                        'manifest_version': 3, 'name': 'fixture', 'version': '1', 'options_page': 'options.html'}))
                    (folder / 'options.html').write_text('<title>Fixture options</title>')
                    loaded = await agent.tool('browser_extension', {'action': 'load', 'path': str(folder)})
                    self.allowed(loaded)
                    ext_id = payload(loaded)['id']
                    for action in ('reload', 'logs', 'trigger_action', 'open_popup', 'open_options'):
                        self.allowed(await agent.tool('browser_extension', {
                            'action': action, 'id': ext_id, 'tab_target_id': 'T1'}))
                    # Reconnect reapplication must obey the same policy and take the edited source.
                    (folder / 'new.js').write_text('/* fixture update */')
                    loads = len(h.calls('ext.load'))
                    await ctl.reapply_extensions()
                    self.assertEqual(len(h.calls('ext.load')), loads + 1)
                    page = 'chrome-extension://' + ext_id + '/options.html'
                    for name, args in (('browser_navigate', {'url': page}),
                                       ('browser_tabs', {'action': 'new', 'url': page})):
                        self.allowed(await agent.tool(name, args))
                    self.allowed(await agent.tool('browser_tabs', {'action': 'close'}))
                    # Return to the tab this agent logged in with, then list and close it.
                    self.allowed(await agent.tool('browser_tabs', {'action': 'select', 'index': 0}))
                    self.allowed(await agent.tool('browser_tabs', {'action': 'list'}))
                    self.allowed(await agent.tool('browser_tabs', {'action': 'close', 'index': 0}))
            finally:
                await h.stop()

    def allowed(self, result):
        self.assertFalse(result.get('isError'), result)
        self.assertIsNone(refusal(result), result)
        self.assertNotIn('Page content withheld', json.dumps(result))

    async def test_every_page_read_and_own_tab_close_after_each_password_trigger(self):
        for trigger in ('agent_login_fill', 'agent_login_submit', 'viewer_fill', 'owner_typed_manual',
                        'owner_typed_automatic', 'save_offer'):
            with self.subTest(trigger=trigger):
                await self.exercise(trigger)

    async def test_manual_and_automatic_resume_preserve_typed_values_without_emptying_or_checking(self):
        for trigger in ('owner_typed_manual', 'owner_typed_automatic'):
            with self.subTest(trigger=trigger):
                await self.exercise(trigger, read_tools=False)

    async def test_start_dialog_close_and_reconnect_never_check_or_empty_password_fields(self):
        h = Harness(typed={'T1': True}, page_value='Owner-entered fixture')
        with fast_engine():
            ctl = await h.start()
            try:
                agent = await h.agent('orca_agent')
                self.allowed(await agent.tool('browser_snapshot'))
                self.assertFalse(h.calls('page.typed_password'))
                ctl._engine_event('event.dialog', {'target_id': 'T1', 'state': 'opened', 'type': 'alert'})
                ctl._engine_event('event.dialog', {'target_id': 'T1', 'state': 'closed', 'type': 'alert'})
                self.allowed(await agent.tool('browser_snapshot'))
                ctl.engine.proc.kill()
                await h.until(lambda: ctl.engine.generation >= 2 and ctl.engine.state == 'connected'
                              and ctl.targets_known and not ctl.certs.scanning)
                self.allowed(await agent.tool('browser_snapshot'))
                self.assertIn('Owner-entered fixture', json.dumps(await agent.tool('browser_snapshot')))
                self.assertFalse(h.calls('page.typed_password'))
                self.assertFalse(h.calls('page.clear_passwords'))
                state = payload(await agent.tool('browser_status'))['control']
                self.assertFalse(set(state) & {'quarantines', 'credential_tabs', 'pages_unchecked'})
                event_enum = next(t for t in policy.OM_TOOLS if t['name'] == 'browser_wait')['inputSchema']['properties']['events']['items']['enum']
                self.assertNotIn('quarantine', event_enum)
            finally:
                await h.stop()

    async def test_extension_tools_pages_and_reconnect_keep_owner_control_and_stop_gates(self):
        h = Harness()
        folder = h.home / 'dev/owner-gate-extension'
        folder.mkdir(parents=True)
        (folder / 'manifest.json').write_text(json.dumps({
            'manifest_version': 3, 'name': 'fixture', 'version': '1', 'options_page': 'options.html'}))
        (folder / 'options.html').write_text('<title>Fixture options</title>')
        with fast_engine():
            ctl = await h.start()
            try:
                agent = await h.agent('orca_agent')
                ext_id = payload(await agent.tool('browser_extension', {'action': 'load', 'path': str(folder)}))['id']
                for mode, code in (('owner', 'owner_control'), ('stopped', 'stopped')):
                    with self.subTest(mode=mode):
                        if mode == 'owner':
                            ctl.control.takeover('owner_ui')
                        else:
                            ctl.control.stop_agents('owner_ui')
                        loads = len(h.calls('ext.load'))
                        for action in ('load', 'reload', 'logs', 'trigger_action', 'open_popup', 'open_options'):
                            result = await agent.tool('browser_extension', {
                                'action': action, 'id': ext_id, 'path': str(folder), 'tab_target_id': 'T1'})
                            if mode == 'owner' and action == 'logs':
                                self.assertFalse(result.get('isError'))
                            else:
                                self.assertEqual(refusal(result), code, (mode, action, result))
                        page = 'chrome-extension://' + ext_id + '/options.html'
                        for name, args in (('browser_navigate', {'url': page}),
                                           ('browser_tabs', {'action': 'new', 'url': page})):
                            self.assertEqual(refusal(await agent.tool(name, args)), code)
                        await ctl.reapply_extensions()
                        self.assertEqual(len(h.calls('ext.load')), loads)
                        await ctl.resume('owner_ui')
            finally:
                await h.stop()


if __name__ == '__main__':
    unittest.main()
