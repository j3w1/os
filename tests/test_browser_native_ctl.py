"""The Password Manager extension's requests and the private viewer's Password Manager panel, controller side
(kit/lib/ce_browser_ctl/native.py, fill.py and the facade's panel calls, #137 R9 and R13), mocked: the native host's
requests over the controller's socket as the native_host principal, the owner's panel through the UI facade, a fake
vault behind the broker client, and test_browser_login's scripted site behind the engine protocol.
kit/browser/extension/PROTOCOL.md is the contract.

What must hold (the owner's redesign: DevTools stays, so code an agent runs can run as the extension):
- only hello, save_offer, login_result and dismiss are served to the native host; the ops that carried or granted a
  value (credential, accounts, save_confirm, fill_open, fill_close) are refused, and no native.* answer carries a
  value;
- an offer needs the owner's control, lives in memory only, and only a
  login reported as a success is listed and saved; the owner saves it in the panel, once, honoring the version of
  the password the panel showed, and a partial save stays in the panel without a value; Dismiss drops it;
- the owner's viewer fill puts the account's values into the frame whose origin the account lists, through
  page.fill_secret with that origin and document, only in an owner mode, in the epoch and on the document the panel
  looked at; it submits nothing; no value is in an answer, an event, a log or the journal;
- Resume preserves page fields and waits for
  a fill the engine is still doing.
"""
import asyncio
import json
import threading
import time
import unittest
from unittest.mock import patch

import support  # noqa: F401  (kit/lib on the path; owner guard)

import ce_password_manager as pm
from ce_browser_ctl import facade, fill, native, server
from ce_browser_ctl.control import Refused, Session
from ce_browser_ctl.engine import EngineError
from test_browser_login import (A, C, DEV, F, LAN, PAGES, PASSWORD, PROD, USERNAME, Case, P, Tab,
                                field)
from test_browser_controller import FakeDesktop

TYPED = 'Typed-N3w-Passw0rd-Sentinel'
#: A site on the public internet over plain http: no fill origin (R12).
PUBLIC_HTTP = 'http://shop.example.test'
#: The ops the owner's redesign removed, with the fields they took: none may reach the vault or answer a value.
REMOVED = {
    'native.credential': lambda w: {'account_id': w.acct['id'], 'field': 'PASSWORD', 'frame_origin': A},
    'native.accounts': lambda w: {'origin': A, 'frame_origin': A},
    'native.save_confirm': lambda w: {'offer_id': 'abc', 'account': w.acct['id']},
    'native.fill_open': lambda w: {'epoch': w.ctl.control.epoch},
    'native.fill_close': lambda w: {'fill_id': 'F1'},
}


class Host:
    """The native host's side of control.sock: one request per connection, principal native_host."""

    def __init__(self, world):
        self.w, self.n = world, 0

    async def __call__(self, op, **fields):
        import socket
        self.n += 1
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(str(self.w.d / ('native_host-' + str(self.n))))
        sock.connect(str(self.w.d / 'c.sock'))
        reader, writer = await asyncio.open_unix_connection(sock=sock)
        writer.write((json.dumps({'v': 1, 'op': op, **fields}) + '\n').encode())
        await writer.drain()
        reply = json.loads(await asyncio.wait_for(reader.readline(), 10))
        writer.close()
        self.w.results.append(reply)
        return reply


def code(reply):
    return None if reply.get('ok') else reply.get('code')


class Base(Case):
    #: Pages used by the extension offer fixtures.
    world_tabs = {'T1': 'login', 'S1': 'shop', 'S2': 'local-dev'}

    def go(self, body, tabs=None):
        async def wrapped(w):
            await body(w, Host(w), facade.UiFacade(w.ctl))
        # Controller startup and control changes clear the clipboard through Desktop.
        with patch.object(server, 'Desktop', side_effect=lambda cfg: FakeDesktop()):
            self.world(wrapped, tabs=tabs or self.world_tabs, listen=True)

    def never(self, w, *values):
        """None of the values anywhere a value must never be: replies and the panel's answers (w.results), status,
        events, the controller's log, the vault's request log, the journal and the state folder."""
        blobs = {'results': json.dumps(w.results, default=str), 'status': json.dumps(w.ctl.status()),
                 'events': json.dumps(list(w.ctl.control.events.items)), 'logs': '\n'.join(w.logs),
                 'vault': json.dumps(w.vault.calls)}
        for path in w.config.state.rglob('*'):
            if path.is_file():
                blobs[str(path)] = path.read_text(errors='replace')
        for value in values:
            for name, blob in blobs.items():
                self.assertNotIn(value, blob, name)
                self.assertNotIn(pm.value_to_b64(value), blob, name)

    async def offer(self, host, frame=A, username=USERNAME, outcome='success', password=TYPED):
        made = await host('native.save_offer', frame_origin=frame, username=username, password=password,
                          form_signature='form:1:login')
        self.assertTrue(made['ok'], made)
        if outcome:
            self.assertTrue((await host('native.login_result', offer_id=made['offer_id'], outcome=outcome,
                                        signal='navigated'))['ok'])
        return made['offer_id']

    async def refused(self, w, call):
        """The facade call's refusal code (the panel's answer), recorded with the results."""
        try:
            got = await call
        except Refused as r:
            w.results.append({'refused': r.code, 'message': str(r)})
            return r.code
        w.results.append(got)
        self.fail('not refused: ' + json.dumps(got))

    def journal(self, w):
        try:
            text = (w.config.state / 'journal.jsonl').read_text()
        except FileNotFoundError:
            return []
        return [json.loads(line) for line in text.splitlines()]


# ======================================================================================================
# The extension's requests: four ops, no value
# ======================================================================================================

class NativeTests(Base):
    def test_hello_and_only_the_four_ops_are_served(self):
        async def body(w, host, ui):
            hello = await host('native.hello', extension_version='1.0.0')
            self.assertEqual(hello, {'v': 1, 'ok': True, 'controller_version': '1', 'owner_has_control': False,
                                     'epoch': w.ctl.control.epoch})
            w.ctl.control.takeover('owner')
            self.assertTrue((await host('native.hello', extension_version='1.0.0'))['owner_has_control'])
            self.assertEqual(code(await host('native.hello', extension_version='1.0.0', extra=1)), 'refused')
            self.assertEqual(set(native.FIELDS), {'native.hello', 'native.save_offer', 'native.login_result',
                                                  'native.dismiss'})
            self.assertEqual(native.OWNER_CONTROL, {'native.save_offer'})
        self.go(body)

    def test_the_ops_that_carried_a_value_are_refused_and_no_answer_carries_one(self):
        # The owner's redesign: code an agent runs as the extension (through DevTools) asks for a password while the
        # owner holds control. Nothing answers a value or reaches the vault.
        async def body(w, host, ui):
            w.ctl.control.takeover('owner')
            for op, fields in REMOVED.items():
                with self.subTest(op=op):
                    reply = await host(op, **fields(w))
                    self.assertEqual((code(reply), reply['message']), ('refused', 'Not an operation of the OS extension.'))
                    self.assertEqual(set(reply), {'v', 'ok', 'code', 'message'})
            self.assertEqual([c for c in w.vault.calls if c['operation'] != 'pm.tree'], [], 'the vault was never asked')
            self.assertEqual([e['op'] for e in self.journal(w)][-len(REMOVED):], ['native'] * len(REMOVED))
            # Every op that is served, through a whole offer: no reply holds a password, the vault's or the typed one,
            # or a username.
            offer = await self.offer(host)
            self.assertTrue((await host('native.dismiss', offer_id=offer))['ok'])
            for reply in w.results:
                self.assertLessEqual(set(reply), {'v', 'ok', 'code', 'message', 'controller_version', 'owner_has_control',
                                                  'epoch', 'offer_id', 'expires_in'})
            self.never(w, PASSWORD, TYPED)
            self.assertNotIn(USERNAME, json.dumps(w.results))
        self.go(body)

    def test_an_open_offer_needs_control_and_epoch_but_never_checks_pages(self):
        async def body(w, host, ui):
            control = w.ctl.control
            agent = Session('s-agent', P('orca_agent'))
            control.takeover('owner')
            control.check(agent, mutating=False, reads_page=True)
            self.assertEqual(control.mode, 'owner')
            for view in ('page', None):
                with self.assertRaises(Refused) as r:
                    control.check(agent, mutating=True, view=view)
                self.assertEqual(r.exception.code, 'owner_control')
            # Frame reads may be unavailable: an offer needs no page sweep.
            w.site.hooks['page.frames'] = lambda params: (_ for _ in ()).throw(AssertionError('no page check'))
            await self.offer(host, frame=F, outcome=None)
            await self.offer(host, frame=A, outcome=None)
            control.resume('owner')
            control.check(agent, mutating=False, reads_page=True)
            self.assertEqual(len(w.ctl.native.offers), 2, 'open offers survive hand-back')
            control.takeover('owner')
            w.ctl.targets.clear()
            await self.offer(host, frame=C, outcome=None)
            # Only the extension identity read still awaits the engine; losing the admitting epoch there refuses.
            n = len(w.ctl.native.offers)
            w.site.hooks['ext.list'] = lambda params: control.resume('owner') and None
            reply = await host('native.save_offer', frame_origin=A, username='', password=TYPED, form_signature='f')
            self.assertEqual(code(reply), 'agent_in_control')
            self.assertEqual(len(w.ctl.native.offers), n)
            self.never(w, TYPED)
        self.go(body, tabs={'T1': 'login', 'T2': 'framed', 'T3': 'sso-start'})

    def test_the_extension_offers_after_stop_agents_too(self):
        # CTL-3: Stop agents is owner input as well (the viewer forwards the owner's input in it).
        async def body(w, host, ui):
            w.ctl.control.stop_agents('owner')
            self.assertTrue((await host('native.hello', extension_version='1.0.0'))['owner_has_control'])
            await self.offer(host)
            self.assertEqual(w.ctl.status()['extension']['owner_has_control'], True)
            w.ctl.control.resume('owner')
            self.assertEqual(code(await host('native.save_offer', frame_origin=A, username='', password=TYPED,
                                             form_signature='f')), 'agent_in_control')
            self.never(w, TYPED)
        self.go(body)

    def test_only_the_installed_ce_extension_is_answered(self):
        # DELTAB-1: an extension loaded under the CE id from another folder (Load unpacked of a copy with the CE key),
        # or the CE id disabled, gets nothing that needs the owner's control.
        async def body(w, host, ui):
            control = w.ctl.control
            ask = dict(frame_origin=A, username=USERNAME, password=TYPED, form_signature='form:1:login')
            control.takeover('owner')
            self.assertTrue((await host('native.save_offer', **ask))['ok'])
            ce = w.site.extensions[0]
            for change, word in (({'path': str(w.home / 'Downloads/ce-browser/copy')}, 'another folder'),
                                 ({'enabled': False}, 'disabled')):
                w.site.extensions = [dict(ce, **change)]
                with self.subTest(change=change):
                    reply = await host('native.save_offer', **ask)
                    self.assertEqual(code(reply), 'refused')
                    self.assertIn(word, reply['message'])
            w.site.extensions = []
            self.assertIn('not loaded', (await host('native.save_offer', **ask))['message'])
            w.site.extensions = [ce, dict(ce, path='/tmp/elsewhere')]
            self.assertEqual(code(await host('native.save_offer', **ask)), 'refused', 'one of two under the id')
            w.site.hooks['ext.list'] = lambda params: (_ for _ in ()).throw(EngineError(-32002, 'failed', {'reason': 'x'}))
            self.assertEqual(code(await host('native.save_offer', **ask)), 'unavailable')
            del w.site.hooks['ext.list']
            w.site.extensions = [ce]
            self.assertTrue((await host('native.save_offer', **ask))['ok'])
            self.assertEqual(len(w.ctl.native.offers), 2, 'only the installed extension\'s offers were kept')
            self.assertTrue((await host('native.hello', extension_version='1.0.0'))['ok'], 'hello needs no check')
            self.never(w, TYPED)
        self.go(body)

    def test_an_offer_needs_control_lives_in_memory_and_only_a_success_is_saved(self):
        async def body(w, host, ui):
            asked = len(w.site.calls)
            self.assertEqual(code(await host('native.save_offer', frame_origin=A, username=USERNAME, password=TYPED,
                                             form_signature='f')), 'agent_in_control')
            self.assertEqual(w.site.calls[asked:], [], 'without control nothing is even looked at')
            w.ctl.control.takeover('owner')
            made = await host('native.save_offer', frame_origin=A, username=USERNAME, password=TYPED, form_signature='f')
            self.assertEqual(made['expires_in'], native.OFFER_TTL)
            self.assertRegex(made['offer_id'], r'^[A-Za-z0-9_-]{22,64}$')
            failed = made['offer_id']
            self.assertTrue((await host('native.login_result', offer_id=failed, outcome='failure', signal='error'))['ok'])
            self.assertTrue((await host('native.login_result', offer_id=failed, outcome='success', signal='x'))['ok'],
                            'a second report is ignored')
            self.assertIsNone(w.ctl.native.offers[failed].password, 'a failed login\'s value is dropped at once')
            self.assertEqual(await self.refused(w, ui.pm_offer_save({'offer_id': failed, 'account': w.acct['id'],
                                                                     'expected_version': 1})), 'refused')
            unknown = await self.offer(host, outcome='unknown')
            self.assertEqual(await self.refused(w, ui.pm_offer_save({'offer_id': unknown, 'account': w.acct['id'],
                                                                     'expected_version': 1})), 'refused')
            self.assertEqual((await ui.pm_offers())['offers'], [], 'neither is listed')
            self.assertFalse([c for c in w.vault.calls if c['operation'] == 'pm.write'], 'nothing unverified is written')
            self.assertEqual(code(await host('native.dismiss', offer_id='nope')), 'no_offer')
            self.assertTrue((await host('native.dismiss', offer_id=unknown))['ok'])
            self.assertEqual(code(await host('native.login_result', offer_id=unknown, outcome='success', signal='x')),
                             'no_offer')
            # At most MAX_OFFERS, the oldest dropped; and their time runs out.
            ids = [await self.offer(host, outcome=None) for _ in range(native.MAX_OFFERS + 1)]
            self.assertEqual(len(w.ctl.native.offers), native.MAX_OFFERS)
            self.assertNotIn(ids[0], w.ctl.native.offers)
            with patch.object(w.ctl.native, 'wall', lambda: time.time() + native.OFFER_TTL + 1):
                self.assertEqual(code(await host('native.login_result', offer_id=ids[-1], outcome='success',
                                                 signal='x')), 'expired')
            self.assertNotIn(USERNAME, json.dumps(w.ctl.status()['extension']))
            self.never(w, TYPED)
        self.go(body)


# ======================================================================================================
# The panel's save offers
# ======================================================================================================

class PanelTests(Base):
    def test_the_panel_lists_logins_that_worked_with_update_or_create_and_never_a_value(self):
        async def body(w, host, ui):
            w.ctl.control.takeover('owner')
            seq = w.ctl.control.events.seq
            worked = await self.offer(host)
            await self.offer(host, outcome='failure')
            await self.offer(host, outcome=None)
            fresh = await self.offer(host, frame='https://shop.example.test', username='buyer')
            self.assertEqual([e['change'] for e in w.ctl.control.events.since(seq, ['offer'])], ['savable', 'savable'],
                             'the panel hears of each login that worked, by a word only')
            listed = await ui.pm_offers()
            w.results.append(listed)
            rows = {o['offer_id']: o for o in listed['offers']}
            self.assertEqual(set(rows), {worked, fresh}, 'only logins that worked')
            self.assertEqual((rows[worked]['frame_origin'], rows[worked]['username'], rows[worked]['action']),
                             (A, USERNAME, 'update'))
            self.assertEqual({(u['label'], u['password_version']) for u in rows[worked]['update']},
                             {('Demo', 1), ('Framed', 1)}, 'the site\'s password accounts with the same username, and '
                             'each one\'s revision')
            self.assertEqual((rows[fresh]['action'], rows[fresh]['update'], rows[fresh]['create']),
                             ('create', [], {'path': '/web/shop-example-test/buyer/', 'label': 'shop.example.test (buyer)'}))
            self.assertEqual(rows[worked]['create']['path'], '/web/127-0-0-1-9100/demo-user-example-test/')
            for row in listed['offers']:
                self.assertNotIn('password', row)
            # The path comes from ce_pm_api.suggested_path: a taken one in the same partition gets -2.
            w.vault.add('/web/shop-example-test/buyer/', ['https://shop.example.test'], alias=PROD, label='Taken')
            w.vault.add('/web/127-0-0-1-9100/demo-user-example-test/', ['https://other.example.test'], alias=PROD)
            w.ctl.native.forget_tree()
            rows = {o['offer_id']: o for o in (await ui.pm_offers())['offers']}
            self.assertEqual(rows[fresh]['create']['path'], '/web/shop-example-test/buyer-2/')
            self.assertEqual(rows[worked]['create']['path'], '/web/127-0-0-1-9100/demo-user-example-test/',
                             'a dev login\'s path is taken only in dev')
            self.assertEqual({c['on_behalf'] for c in w.vault.calls}, {'owner_ui'})
            self.never(w, TYPED)
        self.go(body)

    def test_update_adds_the_password_to_the_history_once_honoring_the_revision_the_panel_showed(self):
        async def body(w, host, ui):
            w.ctl.control.takeover('owner')
            offer = await self.offer(host)
            [row] = (await ui.pm_offers())['offers']
            demo = next(u for u in row['update'] if u['account_id'] == w.acct['id'])
            self.assertEqual(await self.refused(w, ui.pm_offer_save({'offer_id': offer, 'account': w.idp['id'],
                                                                     'expected_version': 1})), 'origin_mismatch')
            self.assertEqual(await self.refused(w, ui.pm_offer_save({'offer_id': offer, 'account': 'nobody',
                                                                     'expected_version': 1})), 'unknown_account')
            # The account changed since the panel looked: a conflict, nothing written, the offer kept for another try.
            held = w.vault.held('/web/example/demo/')
            held['revision'] = 2
            self.assertEqual(await self.refused(w, ui.pm_offer_save({'offer_id': offer, 'account': w.acct['id'],
                                                                     'expected_version': demo['password_version']})),
                             'conflict')
            self.assertEqual([e['value'] for e in held['entries']], [PASSWORD], 'nothing written')
            kept = w.ctl.native.offers[offer]
            self.assertEqual((kept.state, kept.password), ('open', TYPED))
            [row] = (await ui.pm_offers())['offers']
            demo = next(u for u in row['update'] if u['account_id'] == w.acct['id'])
            self.assertEqual(demo['password_version'], 2, 'the panel shows the revision now')
            # Agents in control again: the owner's own panel still saves (no page is involved).
            w.ctl.control.resume('owner')
            default = held['default']
            saved = await ui.pm_offer_save({'offer_id': offer, 'account': w.acct['id'], 'expected_version': 2})
            self.assertEqual(saved, {'outcome': 'updated', 'account_id': w.acct['id'], 'default': False})
            self.assertEqual([e['value'] for e in held['entries']], [PASSWORD, TYPED], 'a history entry')
            self.assertEqual(held['default'], default, 'Update never changes the Default')
            writes = [c for c in w.vault.calls if c['operation'] == 'pm.write']
            # Labelled browser_save: the broker records the entry's source so (R2, PES #149 integration).
            self.assertEqual(writes[-1], {'operation': 'pm.write', 'alias': DEV, 'action': 'add_entry',
                                          'account': '/web/example/demo/', 'expected_version': 2,
                                          'label': 'browser_save', 'on_behalf': 'owner_ui'})
            self.assertEqual(len(writes), 2, 'the conflict and the save: one write applied')
            self.assertEqual(await self.refused(w, ui.pm_offer_save({'offer_id': offer, 'account': w.acct['id'],
                                                                     'expected_version': 3})), 'no_offer',
                             'saved at most once')
            for bad in ({'offer_id': offer}, {'offer_id': offer, 'account': w.acct['id']},
                        {'offer_id': offer, 'account': w.acct['id'], 'expected_version': 2, 'new': {}}, 'x',
                        {'offer_id': offer, 'account': w.acct['id'], 'expected_version': 2, 'default': 'yes'}):
                self.assertEqual(await self.refused(w, ui.pm_offer_save(bad)), 'refused')
            self.assertEqual([(e['op'], e.get('outcome')) for e in self.journal(w) if e['op'] == 'ui.offer_save'][-1],
                             ('ui.offer_save', 'refused:refused'))
            self.assertIn(('ui.offer_save', 'ok'), [(e['op'], e.get('outcome')) for e in self.journal(w)])
            # A password the history holds already: nothing to write, and nothing was.
            w.ctl.control.takeover('owner')
            offer = await self.offer(host)
            saved = await ui.pm_offer_save({'offer_id': offer, 'account': w.acct['id'], 'expected_version': 3})
            self.assertEqual(saved, {'outcome': 'unchanged', 'account_id': w.acct['id'], 'default': False})
            self.assertEqual(([e['value'] for e in held['entries']], held['revision']), ([PASSWORD, TYPED], 3))
            self.assertNotIn(offer, w.ctl.native.offers)
            self.never(w, TYPED)
        self.go(body)

    def test_save_as_default_is_the_owners_explicit_choice(self):
        async def body(w, host, ui):
            w.ctl.control.takeover('owner')
            held = w.vault.held('/web/example/demo/')
            # A new password, saved as the Default: one add_entry with as_default.
            offer = await self.offer(host)
            saved = await ui.pm_offer_save({'offer_id': offer, 'account': w.acct['id'], 'expected_version': 1,
                                            'default': True})
            self.assertEqual(saved, {'outcome': 'updated', 'account_id': w.acct['id'], 'default': True})
            self.assertEqual(w.vault.password(held), TYPED)
            self.assertEqual([e['value'] for e in held['entries']], [PASSWORD, TYPED], 'the old Default stays in history')
            write = [c for c in w.vault.calls if c['operation'] == 'pm.write'][-1]
            self.assertEqual((write['action'], write['as_default'], write['on_behalf']), ('add_entry', True, 'owner_ui'))
            # One the history holds already becomes the Default: set PASSWORD finds it there.
            offer = await self.offer(host, password=PASSWORD)
            saved = await ui.pm_offer_save({'offer_id': offer, 'account': w.acct['id'], 'expected_version': 2,
                                            'default': True})
            self.assertEqual(saved['outcome'], 'updated')
            self.assertEqual((w.vault.password(held), len(held['entries'])), (PASSWORD, 2))
            self.assertEqual([(c['action'], c['label']) for c in w.vault.calls if c['operation'] == 'pm.write'][-2:],
                             [('add_entry', 'browser_save'), ('set', 'browser_save')])
            # A new account saved as the Default, or not: its first password is its Default, in one write.
            for n, default in enumerate((True, False)):
                offer = await self.offer(host, frame='https://shop.example.test', username='u' + str(n))
                path = '/web/shop/u' + str(n) + '/'
                saved = await ui.pm_offer_save({'offer_id': offer, 'new': {'path': path, 'label': 'Shop'},
                                                'default': default})
                self.assertEqual((saved['outcome'], saved['default']), ('created', True))
                made = w.vault.held(path, PROD)
                self.assertEqual(([e['value'] for e in made['entries']], w.vault.password(made)), ([TYPED], TYPED))
            self.assertEqual([(c['action'], c['label']) for c in w.vault.calls if c['operation'] == 'pm.write'][-2:],
                             [('add_account', 'browser_save')] * 2)
            # The extension can never ask for it: its requests take exactly their fields.
            self.assertEqual(code(await host('native.save_offer', frame_origin=A, username=USERNAME, password=TYPED,
                                             form_signature='form:1:login', default=True)), 'refused')
            self.never(w, TYPED)
        self.go(body)

    def test_a_new_account_is_created_with_its_password_in_one_write(self):
        async def body(w, host, ui):
            w.ctl.control.takeover('owner')
            offer = await self.offer(host, frame='https://shop.example.test', username='buyer')
            for bad in ({'path': '/Web/x/y/', 'label': 'x'}, {'path': '/web/x/', 'label': 'x'},
                        {'path': '/web/x/y/', 'label': ''}, {'path': '/web/x/y/', 'label': 'a\nb'}, {'path': '/web/x/y/'}):
                with self.subTest(bad=bad):
                    self.assertEqual(await self.refused(w, ui.pm_offer_save({'offer_id': offer, 'new': bad})), 'refused')
            saved = await ui.pm_offer_save({'offer_id': offer, 'new': {'path': '/web/shop/buyer/', 'label': 'Shop'}})
            self.assertEqual(saved['outcome'], 'created')
            made = w.vault.held('/web/shop/buyer/', PROD)
            self.assertEqual(saved['account_id'], made['record']['id'])
            self.assertEqual({k: made['record'][k] for k in ('label', 'origins', 'auth', 'username')},
                             {'label': 'Shop', 'origins': ['https://shop.example.test'], 'auth': 'password',
                              'username': 'buyer'})
            self.assertEqual(w.vault.password(made), TYPED)
            writes = [c for c in w.vault.calls if c['operation'] == 'pm.write']
            self.assertEqual([(c['action'], c['alias'], c['on_behalf']) for c in writes],
                             [('add_account', PROD, 'owner_ui')], 'one write, nothing replayed')
            # A folder that is taken, or an account with an earlier unknown write: the vault wrote nothing, so the offer
            # keeps its password for another save.
            offer = await self.offer(host, frame='https://shop.example.test', username='buyer')
            self.assertEqual(await self.refused(w, ui.pm_offer_save(
                {'offer_id': offer, 'new': {'path': '/web/shop/buyer/', 'label': 'Shop'}})), 'exists')
            self.assertEqual((w.ctl.native.offers[offer].state, w.ctl.native.offers[offer].password), ('open', TYPED))
            saved = await ui.pm_offer_save({'offer_id': offer, 'new': {'path': '/web/shop/buyer2/', 'label': 'Shop'}})
            self.assertEqual(saved['outcome'], 'created')
            offer = await self.offer(host)
            w.vault.fail['pm.write:add_entry'] = 'unresolved_unknown'
            self.assertEqual(await self.refused(w, ui.pm_offer_save({'offer_id': offer, 'account': w.acct['id'],
                                                                     'expected_version': 1})), 'unresolved_unknown')
            self.assertEqual((w.ctl.native.offers[offer].state, w.ctl.native.offers[offer].password), ('open', TYPED))
            del w.vault.fail['pm.write:add_entry']
            # The dev partition holds only the localhost forms (R12): http://localhost goes there.
            offer = await self.offer(host, frame='http://localhost:5173', username='')
            saved = await ui.pm_offer_save({'offer_id': offer, 'new': {'path': '/dev/local/app/', 'label': 'Local'}})
            self.assertEqual(saved['outcome'], 'created')
            self.assertNotIn('username', w.vault.held('/dev/local/app/')['record'])
            self.assertEqual(w.vault.password(w.vault.held('/dev/local/app/')), TYPED)
            self.never(w, TYPED)
        self.go(body)

    def test_lan_offers_go_to_prod_and_a_public_http_one_is_refused(self):
        # R12: a private http origin is a fill origin and is saved to prod; a public http origin is none, and its offer
        # is refused before the vault is asked.
        async def body(w, host, ui):
            w.ctl.control.takeover('owner')
            offer = await self.offer(host, frame=LAN, username='admin')
            [row] = (await ui.pm_offers())['offers']
            self.assertEqual(row['create'], {'path': '/web/192-168-99-20-8080/admin/', 'label': '192.168.99.20:8080 (admin)'})
            saved = await ui.pm_offer_save({'offer_id': offer, 'new': row['create']})
            self.assertEqual(saved['outcome'], 'created')
            self.assertEqual(w.vault.held('/web/192-168-99-20-8080/admin/', PROD)['record']['origins'], [LAN])
            self.assertEqual({c['alias'] for c in w.vault.calls if c['operation'] == 'pm.write'}, {PROD})
            asked = len(w.vault.calls)
            reply = await host('native.save_offer', frame_origin=PUBLIC_HTTP, username='u', password=TYPED,
                               form_signature='form:1:login')
            self.assertEqual(code(reply), 'refused')
            self.assertIn('private host', reply['message'])
            self.assertEqual(w.vault.calls[asked:], [])
            self.assertEqual([o['frame_origin'] for o in w.ctl.native.status()['offers']], [], 'nothing kept')
            self.never(w, TYPED)
        with patch.dict(PAGES, {'public-http': {'origin': PUBLIC_HTTP, 'fields': [field(180, 'username'),
                                                                                    field(181, 'password')]}}):
            self.go(body, tabs={'L1': 'lan-login', 'P1': 'public-http'})

    def test_a_label_or_username_the_vault_would_refuse_is_refused_before_the_vault_and_keeps_the_offer(self):
        # PM-9: the controller checks the vault's own ACCOUNT limits (label 120, username 320), so a value the vault
        # would refuse never reaches it, and the offer keeps its password.
        self.assertEqual((native.LABEL_MAX, native.USERNAME_MAX), (pm.TEXT_LIMITS['label'], pm.TEXT_LIMITS['username']))
        pm.new_record({'label': 'x' * native.LABEL_MAX, 'origins': [A]}, ('web', 'example', 'demo'), 'dev')

        async def body(w, host, ui):
            w.ctl.control.takeover('owner')
            offer = await self.offer(host, frame='https://shop.example.test', username='buyer')
            for label in ('x' * 121, '😀' * 121):
                self.assertEqual(await self.refused(w, ui.pm_offer_save(
                    {'offer_id': offer, 'new': {'path': '/web/shop/buyer/', 'label': label}})), 'refused')
            long = await self.offer(host, frame='https://shop.example.test', username='u' * 321)
            self.assertEqual(await self.refused(w, ui.pm_offer_save(
                {'offer_id': long, 'new': {'path': '/web/shop/long/', 'label': 'Shop'}})), 'refused')
            self.assertFalse([c for c in w.vault.calls if c['operation'] == 'pm.write'], 'nothing reached the vault')
            for oid in (offer, long):
                held = w.ctl.native.offers[oid]
                self.assertEqual((held.state, held.password), ('open', TYPED))
            saved = await ui.pm_offer_save({'offer_id': offer, 'new': {'path': '/web/shop/buyer/', 'label': 'x' * 120}})
            self.assertEqual(saved['outcome'], 'created')
            self.assertEqual(w.vault.held('/web/shop/buyer/', PROD)['record']['label'], 'x' * 120)
            self.never(w, TYPED)
        self.go(body)

    def test_an_unknown_or_refused_save_is_never_written_again_and_an_unreachable_vault_may_be_retried(self):
        async def body(w, host, ui):
            w.ctl.control.takeover('owner')
            update = {'account': w.acct['id'], 'expected_version': 1}
            offer = await self.offer(host)
            w.vault.fail['pm.write:add_entry'] = 'unknown_outcome'
            self.assertEqual(await ui.pm_offer_save({'offer_id': offer, **update}), {'outcome': 'unknown'})
            [shown] = (await ui.pm_offers())['offers']
            self.assertEqual(shown['state'], 'unknown')
            self.assertIn('check the account', shown['note'])
            self.assertIsNone(w.ctl.native.offers[offer].password)
            del w.vault.fail['pm.write:add_entry']
            self.assertEqual(await self.refused(w, ui.pm_offer_save({'offer_id': offer, **update})), 'refused')
            self.assertIn('unknown outcome', w.results[-1]['message'], 'it says why: check the account first')
            self.assertEqual(len([c for c in w.vault.calls if c['operation'] == 'pm.write']), 1, 'never replayed')
            self.assertIn(('ui.offer_save', 'unknown'), [(e['op'], e.get('outcome')) for e in self.journal(w)])
            # A lost broker answer (the connection reset after sending) is unknown as well.
            offer = await self.offer(host)
            w.vault.fail['pm.write:add_entry'] = 'connection reset'
            self.assertEqual((await ui.pm_offer_save({'offer_id': offer, **update}))['outcome'], 'unknown')
            del w.vault.fail['pm.write:add_entry']
            # A refusal the vault answered (busy) consumes the password too (R6): it stays in the panel, without a value.
            offer = await self.offer(host)
            w.vault.fail['pm.write:add_entry'] = 'busy'
            self.assertEqual(await self.refused(w, ui.pm_offer_save({'offer_id': offer, **update})), 'unavailable')
            held = w.ctl.native.offers[offer]
            self.assertEqual((held.state, held.password), ('not_saved', None))
            del w.vault.fail['pm.write:add_entry']
            self.assertEqual(await self.refused(w, ui.pm_offer_save({'offer_id': offer, **update})), 'refused')
            # An unreachable vault changed nothing: the offer keeps its password and its expiry, and may be saved again.
            offer = await self.offer(host)
            held = w.ctl.native.offers[offer]
            w.vault.fail['pm.write:add_entry'] = 'unavailable'
            self.assertEqual(await self.refused(w, ui.pm_offer_save({'offer_id': offer, **update})), 'unavailable')
            self.assertEqual((held.state, held.password, held.expires), ('open', TYPED, held.created + native.OFFER_TTL))
            del w.vault.fail['pm.write:add_entry']
            self.assertEqual((await ui.pm_offer_save({'offer_id': offer, **update}))['outcome'], 'updated')
            for o in w.ctl.native.offers.values():
                self.assertTrue(o.password is None or o.expires <= o.created + native.OFFER_TTL,
                                'no password is held past the offer\'s time')
            self.never(w, TYPED)
        self.go(body)

    def test_two_saves_at_once_write_once(self):
        # R9: the offer is marked saving before the first await, so a second save meanwhile is refused.
        async def body(w, host, ui):
            w.ctl.control.takeover('owner')
            offer = await self.offer(host)
            w.ctl.native.forget_tree()                  # a cold cache: the account lookup waits on pm.tree
            call = w.vault.call

            def slow(request):                          # both saves are in flight at once
                if request['operation'] in ('pm.tree', 'pm.write'):
                    time.sleep(0.3)
                return call(request)
            w.vault.call = slow
            w.ctl.broker._call = slow
            save = {'offer_id': offer, 'account': w.acct['id'], 'expected_version': 1}
            replies = await asyncio.gather(*[self.refused(w, ui.pm_offer_save(save)) if i else ui.pm_offer_save(save)
                                             for i in range(2)])
            self.assertEqual(sorted(str(r.get('outcome') if isinstance(r, dict) else r) for r in replies),
                             ['refused', 'updated'])
            self.assertEqual(len([c for c in w.vault.calls if c['operation'] == 'pm.write']), 1)
            self.never(w, TYPED)
        self.go(body)

    def test_dismiss_drops_an_offer_or_a_partial_one(self):
        async def body(w, host, ui):
            w.ctl.control.takeover('owner')
            offer = await self.offer(host)
            self.assertEqual(await ui.pm_offer_dismiss(offer), {})
            self.assertNotIn(offer, w.ctl.native.offers)
            self.assertEqual(await self.refused(w, ui.pm_offer_dismiss(offer)), 'no_offer')
            partial = await self.offer(host)
            w.vault.fail['pm.write:add_entry'] = 'refused'
            self.assertEqual(await self.refused(w, ui.pm_offer_save({'offer_id': partial, 'account': w.acct['id'],
                                                                     'expected_version': 1})), 'refused')
            self.assertEqual([o['state'] for o in (await ui.pm_offers())['offers']], ['not_saved'])
            await ui.pm_offer_dismiss(partial)
            self.assertEqual((await ui.pm_offers())['offers'], [])
            self.assertEqual(await self.refused(w, ui.pm_offer_dismiss('../x')), 'refused')
            self.assertEqual([e['outcome'] for e in self.journal(w) if e['op'] == 'ui.offer_dismiss'],
                             ['ok', 'refused:no_offer', 'ok', 'refused:refused'])
            # The extension (or code running as it) cannot hide a partial save from the owner, nor drop one being saved.
            partial = await self.offer(host)
            w.vault.fail['pm.write:add_entry'] = 'refused'
            await self.refused(w, ui.pm_offer_save({'offer_id': partial, 'account': w.acct['id'], 'expected_version': 1}))
            del w.vault.fail['pm.write:add_entry']
            self.assertEqual(code(await host('native.dismiss', offer_id=partial)), 'refused')
            saving = await self.offer(host)
            w.ctl.native.offers[saving].state = 'saving'
            self.assertEqual(code(await host('native.dismiss', offer_id=saving)), 'refused')
            self.assertEqual(w.ctl.native.offers[saving].password, TYPED)
            self.assertEqual({w.ctl.native.offers[o].state for o in (partial, saving)}, {'not_saved', 'saving'})
            self.never(w, TYPED)
        self.go(body)

    def test_an_offer_being_saved_outlives_its_time_and_new_offers_until_its_save_settles(self):
        # VIEWER-2: the vault is awaited at each step of a save (the account read, the write). Meanwhile the offer's
        # time runs out (status and the panel expire offers) or MAX_OFFERS new offers arrive. The offer being saved is
        # kept until its save settles: a save that works is done, and a refused one stays in the panel for PARTIAL_TTL.
        cases = [(save, at, kind) for save, steps in (('update', ('pm.tree', 'pm.write:add_entry')),
                                                      ('new', ('pm.write:add_account',)),
                                                      ('partial', ('pm.write:add_account',)))
                 for at in steps for kind in ('expiry', 'offers')]
        for n, (save, at, kind) in enumerate(cases):
            with self.subTest(save=save, at=at, kind=kind):
                async def body(w, host, ui):
                    native_ = w.ctl.native
                    w.ctl.control.takeover('owner')
                    offer = await self.offer(host, frame=A, username=USERNAME)
                    expires = native_.offers[offer].expires
                    original, hit = w.ctl.broker.call, []

                    async def broker(request, **kw):
                        step = request['operation'] + (':' + request['action'] if 'action' in request else '')
                        if step == at and not hit:
                            hit.append(native_.offers.get(offer) and native_.offers[offer].state)
                            if kind == 'expiry':
                                with patch.object(native_, 'wall', lambda: expires + 1):
                                    w.ctl.status()
                            else:
                                for _ in range(native.MAX_OFFERS):
                                    await self.offer(host, username='noise', outcome=None)
                        return await original(request, **kw)
                    w.ctl.broker.call = broker
                    native_._tree.clear()                         # the account is read from the vault during the save
                    path = '/web/example/new' + str(n) + '/'
                    if save == 'partial':
                        w.vault.fail['pm.write:add_account'] = 'rate_limited'
                    request = ({'offer_id': offer, 'account': w.acct['id'], 'expected_version': 1} if save == 'update'
                               else {'offer_id': offer, 'new': {'path': path, 'label': 'New'}})
                    if save == 'partial':
                        self.assertEqual(await self.refused(w, ui.pm_offer_save(request)), 'unavailable')
                    else:
                        self.assertEqual((await ui.pm_offer_save(request))['outcome'],
                                         'updated' if save == 'update' else 'created')
                    self.assertEqual(hit, ['saving'], 'the pressure came while the offer was being saved')
                    if save == 'partial':
                        self.assertNotIn((DEV, path), w.vault.accounts)
                        [shown] = [o for o in (await ui.pm_offers())['offers'] if o['offer_id'] == offer]
                        self.assertEqual(shown['state'], 'not_saved')
                        self.assertGreater(shown['expires_in_s'], native.PARTIAL_TTL - 60)
                    else:
                        stored = w.vault.held('/web/example/demo/' if save == 'update' else path)
                        self.assertIn(TYPED, [e['value'] for e in stored['entries']])
                        self.assertNotIn(offer, native_.offers)
                    self.assertLessEqual(len(native_.offers), native.MAX_OFFERS)
                    self.never(w, TYPED)
                self.go(body)

    def test_the_extension_reaching_an_offer_being_saved_past_its_time_leaves_it(self):
        # VIEWER-2: the extension's dismiss or login result naming an offer whose time ran out while it is saved neither
        # drops it nor ends its save.
        async def body(w, host, ui):
            w.ctl.control.takeover('owner')
            offer = await self.offer(host)
            native_ = w.ctl.native
            native_.offers[offer].state = 'saving'
            late = native_.offers[offer].expires + 1
            with patch.object(native_, 'wall', lambda: late):
                self.assertEqual(code(await host('native.dismiss', offer_id=offer)), 'refused')
                self.assertTrue((await host('native.login_result', offer_id=offer, outcome='failure',
                                            signal='navigated'))['ok'])
            self.assertEqual((native_.offers[offer].state, native_.offers[offer].outcome, native_.offers[offer].password),
                             ('saving', 'success', TYPED))
        self.go(body)

    def test_an_offer_that_expires_while_its_new_account_is_added_is_still_saved(self):
        # FINALB-5 (h2 p6): the offer's 300 s end passes while its new account is added, and the ticker's status write
        # runs the expiry: the save goes on and writes the account with its password.
        async def body(w, host, ui):
            w.ctl.control.takeover('owner')
            now = [time.time()]
            w.ctl.native.wall = lambda: now[0]
            offer = await self.offer(host, frame='https://shop.example.test', username='u')
            gate, real, seen = threading.Event(), w.ctl.broker._call, []

            def slow(request):
                if request.get('operation') == 'pm.write':
                    seen.append(request.get('action'))
                    if request.get('action') == 'add_account':
                        gate.wait(5)
                return real(request)
            w.ctl.broker._call = slow
            save = asyncio.ensure_future(ui.pm_offer_save({'offer_id': offer, 'new': {'path': '/web/shop/u/',
                                                                                     'label': 'Shop'}}))
            await asyncio.sleep(0.1)
            now[0] += native.OFFER_TTL + 1
            w.ctl.status()
            gate.set()
            self.assertEqual((await save)['outcome'], 'created')
            self.assertEqual(seen, ['add_account'], 'the account was created with its password')
            self.assertEqual(w.vault.password(w.vault.held('/web/shop/u/', PROD)), TYPED)
            self.never(w, TYPED)
        self.go(body, tabs={'S1': 'shop'})

    def test_the_panels_dismiss_of_an_offer_being_saved_is_refused(self):
        # FINALB-10 (h2 p4, M12): the owner's Dismiss while the vault still writes the offer.
        async def body(w, host, ui):
            w.ctl.control.takeover('owner')
            offer = await self.offer(host, frame='https://shop.example.test', username='u')
            gate, real = threading.Event(), w.ctl.broker._call

            def slow(request):
                if request.get('operation') == 'pm.write':
                    gate.wait(5)
                return real(request)
            w.ctl.broker._call = slow
            save = asyncio.ensure_future(ui.pm_offer_save({'offer_id': offer, 'new': {'path': '/web/shop/u/',
                                                                                     'label': 'Shop'}}))
            await asyncio.sleep(0.1)
            try:
                self.assertEqual(await self.refused(w, ui.pm_offer_dismiss(offer)), 'refused')
            finally:
                gate.set()
                await asyncio.gather(save, return_exceptions=True)
            self.assertNotIn(offer, w.ctl.native.offers, 'saved, not dismissed')
        self.go(body, tabs={'S1': 'shop'})

    def test_a_new_account_the_vault_did_not_take_may_be_saved_again_and_a_refused_one_never(self):
        # FINALB-10 (M13), after PES #149's one-write save: the vault could not be reached (nothing written), so the
        # offer keeps its password; the vault refused it, so the offer is answered and never written again.
        async def body(w, host, ui):
            w.ctl.control.takeover('owner')
            offer = await self.offer(host, frame='https://shop.example.test', username='u')
            w.vault.fail['pm.write:add_account'] = 'unavailable'
            self.assertEqual(await self.refused(w, ui.pm_offer_save({'offer_id': offer, 'new': {
                'path': '/web/shop/u/', 'label': 'Shop'}})), 'unavailable')
            kept = w.ctl.native.offers[offer]
            self.assertEqual((kept.state, kept.password), ('open', TYPED))
            w.vault.fail['pm.write:add_account'] = 'refused'
            self.assertEqual(await self.refused(w, ui.pm_offer_save({'offer_id': offer, 'new': {
                'path': '/web/shop/u/', 'label': 'Shop'}})), 'refused')
            self.assertEqual((kept.state, kept.password), ('not_saved', None))
            del w.vault.fail['pm.write:add_account']
            self.assertEqual(await self.refused(w, ui.pm_offer_save({'offer_id': offer, 'new': {
                'path': '/web/shop/u2/', 'label': 'Shop'}})), 'refused')
            self.assertEqual([c['action'] for c in w.vault.calls if c['operation'] == 'pm.write'],
                             ['add_account', 'add_account'])
            self.assertFalse([k for k in w.vault.accounts if k[1].startswith('/web/shop/')])
            self.never(w, TYPED)
        self.go(body, tabs={'S1': 'shop'})

    def test_an_update_goes_only_to_a_password_account(self):
        # FINALB-15: the panel lists only password accounts for an update, but a crafted request named an SSO account of
        # the same site: refused, nothing written, and the offer keeps its password for another save.
        async def body(w, host, ui):
            w.ctl.control.takeover('owner')
            sso = w.vault.add('/web/example/sso/', [A], password=None, auth='sso', label='SSO login')
            offer = await self.offer(host)
            self.assertEqual(await self.refused(w, ui.pm_offer_save({'offer_id': offer, 'account': sso['id'],
                                                                     'expected_version': 0})), 'refused')
            self.assertIsNone(w.vault.password(w.vault.held('/web/example/sso/')))
            self.assertFalse([c for c in w.vault.calls if c['operation'] == 'pm.write'])
            self.assertEqual((w.ctl.native.offers[offer].state, w.ctl.native.offers[offer].password), ('open', TYPED))
        self.go(body)

    def test_a_new_offer_is_refused_when_every_offer_is_being_saved(self):
        async def body(w, host, ui):
            w.ctl.control.takeover('owner')
            for _ in range(native.MAX_OFFERS):
                w.ctl.native.offers[await self.offer(host)].state = 'saving'
            reply = await host('native.save_offer', frame_origin=A, username=USERNAME, password=TYPED,
                               form_signature='form:1:login')
            self.assertEqual(code(reply), 'unavailable')
            self.assertEqual({o.state for o in w.ctl.native.offers.values()}, {'saving'})
            self.assertEqual(len(w.ctl.native.offers), native.MAX_OFFERS)
        self.go(body)


# ======================================================================================================
# The owner's viewer fill
# ======================================================================================================

class ViewerFillTests(Base):
    world_tabs = {'T1': 'login', 'T2': 'framed', 'T3': 'login-get', 'T4': 'home', 'T5': 'signup-first'}

    def spy(self, w):
        """Records what page.fill_secret was asked, without the value."""
        seen = []
        w.site.hooks['page.fill_secret'] = lambda params: seen.append({k: v for k, v in params.items() if k != 'value'})
        return seen

    def test_the_owner_fills_a_tabs_login_form_from_the_panel_and_submits_it_themself(self):
        async def body(w, host, ui):
            control = w.ctl.control
            seen = self.spy(w)
            tabs = await ui.fill_tabs()
            self.assertEqual({t['tab']: t['origin'] for t in tabs}, {'T1': A, 'T2': A, 'T3': A, 'T4': A, 'T5': A})
            control.takeover('owner')
            looked = await ui.fill_accounts('T1')
            w.results.append(looked)
            self.assertEqual((looked['tab'], looked['origin'], looked['document'], looked['epoch'], looked['login_origins']),
                             ('T1', A, w.site.tabs['T1'].loader, control.epoch, [A]))
            self.assertEqual({a['label'] for a in looked['accounts']}, {'Demo', 'Framed', 'Passkey only'})
            done = await ui.fill_login('T1', w.acct['id'], looked['epoch'], looked['document'])
            w.results.append(done)
            self.assertEqual({k: done[k] for k in ('tab', 'origin', 'filled', 'submitted')},
                             {'tab': 'T1', 'origin': A, 'filled': ['username', 'password'], 'submitted': False})
            self.assertEqual(w.filled('T1'), [('username', USERNAME), ('password', PASSWORD)])
            loader = w.site.tabs['T1'].loader
            self.assertEqual(seen, [{'target_id': 'T1', 'frame_id': 'T1', 'backend_node_id': 10, 'expected_origin': A,
                                     'loader_id': loader},
                                    {'target_id': 'T1', 'frame_id': 'T1', 'backend_node_id': 11, 'expected_origin': A,
                                     'loader_id': loader}], 'the engine checks that origin and document')
            self.assertEqual([(c['field'], c['origin']) for c in w.vault.calls if c['operation'] == 'pm.fill'],
                             [('USERNAME', A), ('PASSWORD', A)])
            self.assertEqual(w.site.submits, [], 'the owner submits')
            [entry] = [e for e in self.journal(w) if e['op'] == 'ui.fill']
            self.assertEqual((entry['principal'], entry['outcome'], entry['origin']), ('owner_ui', 'ok', A))
            # Hand-back preserves the filled field without submitting it.
            await w.ctl.resume('owner')
            self.assertEqual(w.site.cleared, [])
            self.assertIn(PASSWORD, w.site.tabs['T1'].values.values())
            w.site.go(w.site.tabs['T1'], 'home')
            self.never(w, PASSWORD)
        self.go(body)

    def test_a_fill_is_refused_with_a_plain_reason_and_fills_nothing(self):
        async def body(w, host, ui):
            control = w.ctl.control
            look = await ui.fill_accounts('T1')
            # Agents in control: the look works, the fill does not.
            self.assertEqual(await self.refused(w, ui.fill_login('T1', w.acct['id'], look['epoch'], look['document'])),
                             'agent_in_control')
            control.takeover('owner')
            # An epoch change since the look (the look was made before the takeover).
            self.assertEqual(await self.refused(w, ui.fill_login('T1', w.acct['id'], look['epoch'], look['document'])),
                             'control_changed')
            look = await ui.fill_accounts('T1')
            control.stop_agents('owner')
            self.assertEqual(await self.refused(w, ui.fill_login('T1', w.acct['id'], look['epoch'], look['document'])),
                             'control_changed', 'Stop agents after the look is a change too')
            # A document change since the look.
            look = await ui.fill_accounts('T1')
            w.site.go(w.site.tabs['T1'], 'login')
            self.assertEqual(await self.refused(w, ui.fill_login('T1', w.acct['id'], look['epoch'], look['document'])),
                             'document_changed')
            look = await ui.fill_accounts('T1')
            args = (look['epoch'], look['document'])
            # An account that does not list the tab's login origin; one that does not exist; a tab CE does not show.
            self.assertEqual(await self.refused(w, ui.fill_login('T1', w.idp['id'], *args)), 'origin_mismatch')
            self.assertEqual(await self.refused(w, ui.fill_login('T1', 'nobody', *args)), 'unknown_account')
            self.assertEqual(await self.refused(w, ui.fill_login('T9', w.acct['id'], *args)), 'unknown_tab')
            self.assertEqual(await self.refused(w, ui.fill_login('T1', w.passkey['id'], *args)), 'no_password')
            # A GET form, whose URL the history keeps (DELTAB-4); a page with no login field.
            for tab, why, page in (('T3', 'get_form', None), ('T4', 'no_login_form', None), ('T3', 'form_target', 'login-named')):
                if page:
                    w.site.tabs[tab] = Tab(tab, page)            # FINALB-8: its form opens in a window it names
                look = await ui.fill_accounts(tab)
                self.assertEqual(await self.refused(w, ui.fill_login(tab, w.acct['id'], look['epoch'], look['document'])), why)
            self.assertEqual(await self.refused(w, ui.fill_login('T1', w.acct['id'], 'x', look['document'])), 'invalid')
            self.assertEqual(w.site.fills, [])
            self.assertEqual([c for c in w.vault.calls if c['operation'] == 'pm.fill'], [], 'the vault was never asked')
            outcomes = [e['outcome'] for e in self.journal(w) if e['op'] == 'ui.fill']
            self.assertEqual(outcomes, ['refused:agent_in_control', 'refused:control_changed', 'refused:control_changed',
                                        'refused:document_changed', 'refused:origin_mismatch', 'refused:unknown_account',
                                        'refused:unknown_tab', 'refused:no_password', 'refused:get_form',
                                        'refused:no_login_form', 'refused:form_target'])
            # A sign-up form next to the login form is never filled: the login form is (signup-first).
            look = await ui.fill_accounts('T5')
            await ui.fill_login('T5', w.acct['id'], look['epoch'], look['document'])
            self.assertEqual({f[2] for f in w.site.fills}, {132, 133})
            self.never(w, PASSWORD)
        self.go(body)

    def test_the_panel_fills_plain_http_only_where_chromium_reached_a_private_address(self):
        # R12 (a), (d): the owner's fill from the panel follows the same address rule as browser_login.
        async def body(w, host, ui):
            control = w.ctl.control
            router = w.vault.add('/web/router/admin/', [LAN], alias=PROD, label='Router')
            control.takeover('owner')
            for address, signal in ((None, 'address_unknown'), ('203.0.113.7', 'address_public'),
                                    ('100.64.0.35', 'address_public')):
                with self.subTest(address=address):
                    w.site.tabs['L1'] = Tab('L1', 'lan-login')
                    with patch.dict(w.site.pages, {'lan-login': dict(PAGES['lan-login'], address=address)}):
                        look = await ui.fill_accounts('L1')
                        self.assertEqual([a['label'] for a in look['accounts']], ['Router'])
                        self.assertEqual(await self.refused(w, ui.fill_login('L1', router['id'], look['epoch'],
                                                                              look['document'])), signal)
            self.assertFalse([c for c in w.vault.calls if c['operation'] == 'pm.fill'], 'the vault was never asked')
            w.site.tabs['L1'] = Tab('L1', 'lan-login')
            look = await ui.fill_accounts('L1')
            done = await ui.fill_login('L1', router['id'], look['epoch'], look['document'])
            self.assertEqual((done['origin'], done['filled']), (LAN, ['username', 'password']))
            self.assertEqual(w.filled('L1'), [('username', USERNAME), ('password', PASSWORD)])
            self.assertEqual({(c['alias'], c['on_behalf']) for c in w.vault.calls if c['operation'] == 'pm.fill'},
                             {(PROD, 'owner_ui')})
            self.never(w, PASSWORD)
        self.go(body, tabs={'L1': 'lan-login'})

    def test_a_frames_login_form_is_filled_for_the_frames_own_origin(self):
        async def body(w, host, ui):
            seen = self.spy(w)
            w.ctl.control.takeover('owner')
            look = await ui.fill_accounts('T2')
            self.assertEqual((look['origin'], look['login_origins']), (A, [F]), 'the frame\'s origin, as CDP reads it')
            self.assertEqual({a['label'] for a in look['accounts']}, {'Framed'})
            self.assertEqual(await self.refused(w, ui.fill_login('T2', w.acct['id'], look['epoch'], look['document'])),
                             'origin_mismatch', 'Demo lists A, the page\'s origin, but not F, the form\'s')
            await ui.fill_login('T2', w.framed['id'], look['epoch'], look['document'])
            self.assertEqual([(s['frame_id'], s['expected_origin']) for s in seen], [('FRAME-F', F), ('FRAME-F', F)])
            self.assertEqual([(c['field'], c['origin']) for c in w.vault.calls if c['operation'] == 'pm.fill'],
                             [('USERNAME', F), ('PASSWORD', F)])
            self.never(w, PASSWORD)
        self.go(body)

    def test_a_resume_during_the_fill_stops_it_and_waits_for_the_value_the_engine_is_putting_in(self):
        async def body(w, host, ui):
            control = w.ctl.control
            control.takeover('owner')
            look = await ui.fill_accounts('T1')
            order = []
            resume = []

            async def username_in_flight(params):
                if params['backend_node_id'] == 10:
                    resume.append(asyncio.ensure_future(w.ctl.resume('owner')))     # the owner presses Resume now
                    await asyncio.sleep(0.3)
                    # FINALB-10 (M22): seen from inside the engine, while the value is still going in.
                    order.append(('username in', resume[0].done(), len(w.site.cleared)))
            w.site.hooks['page.fill_secret'] = username_in_flight
            self.assertEqual(await self.refused(w, ui.fill_login('T1', w.acct['id'], look['epoch'], look['document'])),
                             'agent_in_control', 'no value goes in once Resume is pressed')
            resumed = await resume[0]
            self.assertEqual(order, [('username in', False, 0)],
                             'the resume waited for the value the engine was putting in, and emptied nothing meanwhile')
            self.assertEqual(resumed['mode'], 'agents')
            self.assertEqual(w.filled('T1'), [('username', USERNAME)], 'the password never went in')
            self.never(w, PASSWORD)
        self.go(body)

    def test_a_fill_whose_answer_timed_out_ends_in_the_engine_before_agents_get_control(self):
        # VIEWER-1: the engine runs each request on its own, and the controller's timeout does not stop it. A password
        # fill held in the engine (a page's alert on focus, say) past the controller's wait would go in after Resume
        # gave agents control. That engine is ended, and Resume waits until it has exited: what it held never goes in.
        async def body(w, host, ui):
            control = w.ctl.control
            control.takeover('owner')
            look = await ui.fill_accounts('T1')
            held, go_on = asyncio.Event(), asyncio.Event()

            async def password_held(params):
                if params['backend_node_id'] == 11:
                    held.set()
                    await go_on.wait()                  # the engine still has it; the controller's wait ends
            w.site.hooks['page.fill_secret'] = password_held
            proc = w.ctl.engine.proc
            with patch.object(fill, 'FILL_TIMEOUT', 0.2):
                filling = asyncio.ensure_future(ui.fill_login('T1', w.acct['id'], look['epoch'], look['document']))
                await asyncio.wait_for(held.wait(), 5)
                resumed = asyncio.ensure_future(w.ctl.resume('owner'))      # pressed while the engine holds it
                # DELTA2B-9: bounded, so an engine that is never ended fails this test instead of hanging it.
                self.assertEqual(await asyncio.wait_for(self.refused(w, filling), 10), 'unknown')
                self.assertEqual((await asyncio.wait_for(resumed, 10))['mode'], 'agents')
            ended = proc.exited
            go_on.set()                                     # the page's alert closes
            await asyncio.sleep(0.1)
            self.assertEqual([what for what, _ in w.filled('T1')], ['username'], 'the password never went in')
            self.assertNotIn(PASSWORD, w.site.tabs['T1'].values.values())
            self.assertTrue(ended, 'the engine that held the fill had exited before agents got control')
            self.never(w, PASSWORD)
        self.go(body)


    def test_a_takeover_while_resume_waits_for_the_fill_keeps_the_owner_in_control(self):
        # FINALB-10 (h2 p3, M10): Resume waits for the value the engine is putting in; the owner takes control again
        # meanwhile. That resume is cancelled: agents never get control from it.
        async def body(w, host, ui):
            control = w.ctl.control
            control.takeover('owner')
            look = await ui.fill_accounts('T1')
            gate, resume = asyncio.Event(), []

            async def held(params):
                if params['backend_node_id'] == 10:
                    resume.append(asyncio.ensure_future(w.ctl.resume('owner')))
                    await asyncio.sleep(0.05)
                    control.takeover('owner')
                    await gate.wait()
            w.site.hooks['page.fill_secret'] = held
            filling = asyncio.ensure_future(ui.fill_login('T1', w.acct['id'], look['epoch'], look['document']))
            await w.until(lambda: resume)
            await asyncio.sleep(0.1)
            gate.set()
            await asyncio.gather(filling, return_exceptions=True)
            self.assertEqual((await resume[0])['mode'], 'owner')
            self.assertEqual(control.mode, 'owner', 'a cancelled resume handed control to agents')
            # DELTA2B-9: nor did it empty or check the pages under the owner's hands (server.py's first token guard).
            self.assertEqual(w.site.cleared, [], 'nothing was emptied while the owner holds control')
        self.go(body)

    def test_an_offer_of_the_password_the_viewer_filled_is_answered_like_any_other_and_never_listed(self):
        # The owner's fill is typed into the page by the engine (trusted input), so the extension offers it when the
        # owner submits. It is the vault's own: the panel never lists it and nothing saves it. But its answer, its
        # status, its events and its journal entry are those of any other offer: anything else would tell code running
        # as the extension whether a password it guesses is the vault's.
        async def body(w, host, ui):
            control = w.ctl.control
            control.takeover('owner')
            look = await ui.fill_accounts('T1')
            await ui.fill_login('T1', w.acct['id'], look['epoch'], look['document'])

            async def trace(password):
                seq, journal = control.events.seq, len(self.journal(w))
                offer = await self.offer(host, password=password)
                events = [(e['kind'], e.get('change')) for e in control.events.since(seq)]
                entries = [(e.get('op'), e.get('outcome')) for e in self.journal(w)[journal:]]
                reply = w.results[-2]                   # the save_offer's answer (the login_result's is last)
                return offer, {'reply': sorted(reply), 'events': events, 'journal': entries,
                               'status': sorted(next(o for o in w.ctl.status()['extension']['offers']
                                                     if o['offer_id'] == offer))}
            own, seen_own = await trace(PASSWORD)
            other, seen_other = await trace(TYPED)
            self.assertEqual(seen_own, seen_other, 'the vault\'s own password is answered like a guess that is not')
            listed = [o['offer_id'] for o in (await ui.pm_offers())['offers']]
            self.assertEqual(listed, [other], 'the panel lists only the other one')
            self.assertIsNone(w.ctl.native.offers[own].password, 'it keeps no password')
            self.assertEqual(await self.refused(w, ui.pm_offer_save({'offer_id': own, 'account': w.acct['id'],
                                                                     'expected_version': 1})), 'refused')
            elsewhere = await self.offer(host, frame='https://shop.example.test', username='u', password=PASSWORD)
            self.assertEqual(sorted(o['offer_id'] for o in (await ui.pm_offers())['offers']), sorted([other, elsewhere]),
                             'on another site the same password is no viewer fill: listed')
            with patch.object(w.ctl.native, 'wall', lambda: time.time() + native.OFFER_TTL + 1):
                self.assertFalse(w.ctl.native._was_filled(A, PASSWORD), 'only for the offer\'s time')
            self.never(w, PASSWORD, TYPED)
        self.go(body, tabs={'T1': 'login', 'S1': 'shop'})

    def test_a_fill_that_fails_part_way_reports_the_result_and_clears_a_truncated_field(self):
        async def body(w, host, ui):
            control = w.ctl.control
            control.takeover('owner')
            # The field takes only part of the password (a maxlength): CE empties it and says so.
            look = await ui.fill_accounts('T2')
            self.assertEqual(await self.refused(w, ui.fill_login('T2', w.acct['id'], look['epoch'], look['document'])),
                             'not_filled')
            self.assertEqual(w.site.tabs['T2'].cleared, [121])
            # The password field is refused after the username went in: the username stays.
            def password_hidden(params):
                if params['backend_node_id'] == 11:
                    raise EngineError(-32001, 'hidden', {'refusal': 'hidden'})
            w.site.hooks['page.fill_secret'] = password_hidden
            look = await ui.fill_accounts('T1')
            self.assertEqual(await self.refused(w, ui.fill_login('T1', w.acct['id'], look['epoch'], look['document'])),
                             'refused')
            self.assertIn('the username was filled', w.results[-1]['message'])
            self.assertEqual(w.filled('T1'), [('username', USERNAME)])
            # The engine fails or its answer is lost after the value was sent: unknown.
            for error in (EngineError(-32002, 'failed', {'reason': 'fill_failed'}), TimeoutError()):
                def lost(params, error=error):
                    if params['backend_node_id'] == 11:
                        raise error
                w.site.hooks['page.fill_secret'] = lost
                w.site.go(w.site.tabs['T1'], 'login')
                look = await ui.fill_accounts('T1')
                self.assertEqual(await self.refused(w, ui.fill_login('T1', w.acct['id'], look['epoch'], look['document'])),
                                 'unknown')
            self.never(w, PASSWORD)
        self.go(body, tabs={'T1': 'login', 'T2': 'login-short'})


if __name__ == '__main__':
    unittest.main()
