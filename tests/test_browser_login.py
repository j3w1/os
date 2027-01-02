"""OM Browser logins (kit/lib/om_browser_ctl/login.py, #137 B3b and PES #149 R10, R12), mocked: a scripted site
stands in for the engine (page.login_fields with each frame's remote address, page.fill_secret, page.submit,
page.clear_field), a fake vault for the broker (pm.accounts, pm.fill, pm.totp, pm.login_result, with history entries,
a Default and om_pm_api's caller matrix) and a fake relay for Telegram (codes, human steps). Nothing reaches this
machine's browser, vault or Telegram.

What must hold: the tab's real origin decides, never the agent; nobody is asked before a saved-password login (OD3:
the owner, Hermes, Orca agents and coding workers alike), and every broker request names the requester; the Default is
used unless the login names a history entry; an account left out is the one that lists the tab's origin, never a guess;
a failed login names its entry, changes nothing and is never retried with another (OD6); its outcome is recorded for
the entry, best effort; plain http is filled only in a frame Chromium reached at a private address (R12); a value goes
from the vault (or the owner's reply, or TOTP) straight into page.fill_secret and nowhere else; the outcome is what
the page shows after the submit; codes are used once, exactly, for their own tab and document; waits that end
(declined, expired, cancelled, navigated) end the login explicitly; nothing is retried or guessed.

OM_LIVE_TESTS=1 adds LiveLoginTests: the real engine against Chromium 154 and local fixture sites, in scratch: a
simple login, username first, a provider redirect, a cross-site frame, a failure, a leading-zero code, TOTP across a
period boundary, an unsynchronized clock, an agent's login with no question, two code waits on two tabs (one in the
background), a navigation that invalidates a pending fill, and a field too short for the password.
"""
import asyncio
import builtins
import contextlib
import dataclasses
import html
import json
import os
import pathlib
import re
import socket
import symtable
import sys
import tempfile
import threading
import time
import unittest
import uuid
import types
from unittest.mock import patch

import support  # noqa: F401  (kit/lib on the path; owner guard)
from support import ROOT
from celive import requires_live

import om_password_manager as pm
import om_pm_api
import om_secrets as s
import om_secrets_broker as secrets_broker
import om_browser_instances as instances
from om_browser_ctl import Config, engine, facade, files, fill, login, server
from om_browser_ctl.broker import Broker
from om_browser_ctl.control import Refused, Session
from om_browser_ctl.engine import EngineError, EngineUnavailable
from om_browser_ctl.peers import Principal
from test_browser_controller import Clock, FakeDesktop

PASSWORD = 'S3ntinel-Pass-58Kq!'
IDP_PASSWORD = 'S3ntinel-IdP-Pass-71Zx'
CODE = '0473921'
USERNAME = 'demo.user@example.test'
A = 'http://127.0.0.1:9100'           # a site
B = 'http://localhost:9200'           # an identity provider
C = 'http://127.0.0.1:9300'           # a site that signs in through B
F = 'http://localhost:9501'           # a login form in a frame of A
T = 'http://127.0.0.1:9400'           # a site with automatic TOTP
EVIL = 'http://127.0.0.1:9999'
SOLO = 'http://127.0.0.1:9600'        # a site exactly one account lists
APP = 'https://app.example.test'      # a production site (https)
LAN = 'http://192.168.99.20:8080'      # a device on the owner's network, by address
NAS = 'http://nas.lan'                # one by name
SECOND = 'S3ntinel-Second-Pass-33Lm'  # a history entry's password
PROD = 'password-manager'
OM_ID = 'mknacpmbegbabgjfeficomijcpacbidb'      # the Password Manager's id
DEV = 'password-manager-dev'


def P(kind):
    return Principal(kind, kind.upper(), os.getuid(), os.getpid())


# ======================================================================================================
# The fake vault, relay and site
# ======================================================================================================

#: The controller's own cgroup: what the broker classifies it by (om_pm_api.principal), whatever it says.
CONTROLLER_CGROUP = '0::/om.slice/om-browser.slice/om-browser-controller.service'


def entry_id() -> str:
    return 'e' + uuid.uuid4().hex[:16]


class FakeVault:
    """The vault broker as the controller's Broker sees it, after PES #149: accounts with password history entries and
    a Default, a revision per account, and the caller matrix and exact fields of om_pm_api (the controller is served
    as owner_ui when it says so, else as controller). Values live here and in what the site was filled with; calls
    are recorded without value_b64."""

    def __init__(self):
        self.accounts = {}            # (alias, path) -> {'record', 'entries': [{id, value}], 'default', 'totp', 'revision'}
        self.calls = []
        self.fail = {}                # operation (or 'pm.write:<action>') -> code, or a callable(request)
        self.totp_codes = []          # what pm.totp answers, in order
        self.login_results = []       # (alias, path, entry, outcome, on_behalf), as pm.login_result recorded them

    def add(self, path, origins, alias=DEV, password=PASSWORD, username=USERNAME, auth='password', idp=None,
            totp_auto=False, totp=False, label=None, history=()):
        record = {'schema_version': 1, 'id': str(uuid.uuid4()), 'label': label or path.strip('/').replace('/', ' '),
                  'service': path.split('/')[2].title(), 'origins': list(origins), 'auth': auth, 'totp_auto': totp_auto}
        if username is not None:
            record['username'] = username
        if idp is not None:
            record['idp_account'] = idp
        entries = [{'id': entry_id(), 'value': v} for v in ([password] if password is not None else []) + list(history)]
        self.accounts[(alias, path)] = {'record': record, 'entries': entries, 'totp': totp, 'revision': 1,
                                        'default': entries[0]['id'] if entries else None}
        return record

    # ---------- what tests look at ----------

    @staticmethod
    def password(held) -> str | None:
        """An account's Default value."""
        return next((e['value'] for e in held['entries'] if e['id'] == held['default']), None)

    def held(self, path, alias=DEV):
        return self.accounts[(alias, path)]

    def set_default_value(self, path, value, alias=DEV):
        """The site's password changed under the vault: the Default entry holds `value` now."""
        held = self.held(path, alias)
        next(e for e in held['entries'] if e['id'] == held['default'])['value'] = value

    def entries(self, path, alias=DEV) -> list:
        return [e['id'] for e in self.held(path, alias)['entries']]

    # ---------- the broker ----------

    def call(self, request):
        op = request['operation']
        if op == 'pm.cert_window' and request.get('state') == 'reset':
            self.check(request)
            return {'state': 'reset'}
        self.calls.append({k: v for k, v in request.items() if k != 'value_b64'})
        for key in (op + ':' + str(request.get('action')), op):
            fail = self.fail.get(key)
            if fail is not None:
                if callable(fail):
                    fail = fail(request)
                if fail:
                    raise s.Coded(fail) if fail in s.CODES else ConnectionResetError(fail)
        self.check(request)
        alias = request.get('alias')
        mine = {path: a for (al, path), a in self.accounts.items() if al == alias}
        if op == 'pm.accounts':
            return {'accounts': [
                {'id': a['record']['id'], 'path': path, 'label': a['record']['label'], 'service': a['record']['service'],
                 'username': a['record'].get('username', ''), 'origins': a['record']['origins'],
                 'auth': a['record']['auth'], 'has_password': bool(a['entries']), 'has_totp': a['totp'],
                 'idp_account': a['record'].get('idp_account'), 'totp_auto': a['record']['totp_auto'],
                 'default': a['default'], 'entries': [e['id'] for e in a['entries']]}
                for path, a in mine.items()]}
        if op == 'pm.tree':
            return {'accounts': [{'id': a['record']['id'], 'path': path, 'status': 'ok', 'record': dict(a['record']),
                                  'has_password': bool(a['entries']), 'has_totp': a['totp'], 'revision': a['revision'],
                                  'versions': {'ACCOUNT': a['revision'], **({'PASSWORD': a['revision']}
                                                                            if a['default'] else {})}}
                                 for path, a in mine.items()]}
        account = mine.get(request.get('account')) or next(
            (a for a in mine.values() if a['record']['id'] == request.get('account')), None)
        if op == 'pm.fill':
            if account is None:
                raise s.Coded('absent')
            if request['origin'] not in account['record']['origins']:
                raise s.Coded('refused')
            if request['field'] == 'USERNAME':
                if 'username' not in account['record']:
                    raise s.Coded('absent')
                return {'value': account['record']['username'], 'account_id': account['record']['id'],
                        'field': 'USERNAME', 'entry': None, 'default': False}
            if account['record']['auth'] != 'password':
                raise s.Coded('refused')
            want = request.get('entry', account['default'])
            entry = next((e for e in account['entries'] if e['id'] == want), None)
            if entry is None:
                raise s.Coded('absent')
            if request.get('browser_login') is True:
                last = entry.get('last_login')
                if isinstance(last, dict) and last.get('outcome') == 'failure':
                    retry = entry.get('login_retry')
                    if isinstance(retry, dict) and retry.get('state') == 'allowed' and retry.get('failed_at') == last['at']:
                        retry['state'] = 'consumed'
                    else:
                        raise s.LoginFailedBefore(entry['id'], last['at'])
            return {'value': entry['value'], 'account_id': account['record']['id'], 'field': 'PASSWORD',
                    'entry': entry['id'], 'default': entry['id'] == account['default']}
        if op == 'pm.totp':
            if account is None or not account['record']['totp_auto'] or request['origin'] not in account['record']['origins']:
                raise s.Coded('refused')
            return {'code': self.totp_codes.pop(0), 'valid_for_s': 20, 'account_id': account['record']['id']}
        if op == 'pm.login_result':
            if account is None or request['entry'] not in [e['id'] for e in account['entries']] \
                    or request['outcome'] not in login.LOGIN_OUTCOMES:
                raise s.Coded('refused')
            self.login_results.append((alias, request['account'], request['entry'], request['outcome'],
                                       request['on_behalf']))
            return {'recorded': True}
        if op == 'pm.write':
            return self.write(request, alias, account)
        raise s.Coded('refused')

    def check(self, request):
        """om_pm_api's table: the controller's principal for this on_behalf may make this operation, with exactly its
        fields (label and on_behalf optional everywhere)."""
        op = request['operation']
        spec = om_pm_api.OPERATIONS.get(op)
        who = om_pm_api.principal(om_pm_api.MODE_CONTROLLER, CONTROLLER_CGROUP, request.get('on_behalf'))
        if spec is None or who not in spec[2] or not isinstance(request.get('on_behalf'), str):
            raise s.Coded('refused')
        required, optional = spec[0], spec[1]
        if op == 'pm.write':
            more = om_pm_api.WRITE_FIELDS.get(request.get('action'))
            if more is None:
                raise s.Coded('malformed')
            required, optional = required | more[0], more[1]
        fields = set(request) - {'operation'} - om_pm_api.COMMON_OPTIONAL
        if not required <= fields or not fields <= required | optional:
            raise s.Coded('malformed')

    def write(self, request, alias, account):
        action = request['action']
        if action == 'add_account':
            if (alias, request['account']) in self.accounts:
                raise s.Coded('exists')
            value = [pm.value_from_b64(request['value_b64'])] if 'value_b64' in request else []
            rec = self.add(request['account'], request['record']['origins'], alias=alias,
                           password=value[0] if value else None, username=request['record'].get('username'),
                           label=request['record']['label'])
            held = self.accounts[(alias, request['account'])]
            return {'action': action, 'account': request['account'], 'account_id': rec['id'], 'revision': 1,
                    'entry': held['default'], 'default': held['default'], 'changed': True, 'verified': True,
                    'values_emitted': False}
        if account is None:
            raise s.Coded('absent')
        if 'expected_version' in request and request['expected_version'] != account['revision']:
            raise s.Coded('conflict')          # changed since the writer looked: nothing written
        value = pm.value_from_b64(request['value_b64'])
        found = next((e for e in account['entries'] if e['value'] == value), None)
        if action == 'add_entry':
            if found is not None:
                raise s.Coded('duplicate_value')
            found = {'id': entry_id(), 'value': value}
            account['entries'].append(found)
            if request.get('as_default') is True:
                account['default'] = found['id']
        elif action == 'set' and request['field'] == 'PASSWORD':
            # The owner's own change: the value (found in the history, or added) becomes the confirmed Default.
            if found is None:
                found = {'id': entry_id(), 'value': value}
                account['entries'].append(found)
            account['default'] = found['id']
        else:
            raise s.Coded('refused')
        account['revision'] += 1
        return {'action': action, 'account': request['account'], 'account_id': account['record']['id'],
                'revision': account['revision'], 'entry': found['id'], 'default': account['default'], 'changed': True,
                'verified': True, 'values_emitted': False}


class FakeRelay:
    """The relay's browser socket: prompts are recorded, never sent anywhere."""

    def __init__(self):
        self.requests, self.n = [], 100
        self.down = False
        self.refuse = None               # a code auth.request is answered with

    async def request(self, payload):
        self.requests.append(payload)
        if self.down:
            from om_browser_ctl.auth import RelayUnavailable
            raise RelayUnavailable('down')
        if self.refuse and payload['op'] == 'auth.request':
            return {'ok': False, 'code': self.refuse}
        if payload['op'] not in ('auth.request', 'auth.cancel'):
            return {'ok': False, 'code': 'invalid'}          # the relay knows no auth.source (PES #149)
        self.n += 1
        return {'ok': True, 'message_id': self.n}

    def asked(self, kind=None):
        return [r for r in self.requests if r['op'] == 'auth.request' and (kind is None or r['kind'] == kind)]


def field(node, kind, frame=None, origin=None, **extra):
    return {'node': node, 'kind': kind, 'frame': frame, 'origin': origin, 'visible': True, 'enabled': True, 'form': 0,
            'max_length': None, **extra}


class Tab:
    def __init__(self, target, page):
        self.target, self.page, self.n = target, page, 1
        self.values, self.errors, self.cleared = {}, 0, []
        #: A tab that is not the one shown: the engine submits its form with the form's own control.
        self.background = False
        #: A password field of the tab holds a value someone typed (page.typed_password).
        self.typed = False

    @property
    def loader(self):
        return 'L-' + self.target + '-' + str(self.n)


class Site:
    """Scripted pages behind the engine protocol. A page: {origin, fields, signals, submit}, where submit(site, tab,
    node) returns the next page's name (a new document, or the same document with 'spa': True on the next page),
    'error' (an error on the same document), or None (nothing visible happens)."""

    def __init__(self, pages, tabs):
        self.pages = pages
        self.tabs = {t: Tab(t, p) for t, p in tabs.items()}
        self.fills, self.submits, self.calls, self.cleared = [], [], [], []
        self.on_event = None
        self.hooks = {}
        #: The browser's extensions (ext.list): the Password Manager, from its installed folder.
        self.extensions = [{'id': OM_ID, 'name': 'Password Manager', 'path': str(files.OM_EXTENSION), 'enabled': True}]

    def spawn(self, argv, env, on_event, log):
        self.on_event = on_event
        return FakeEngineProcess(self)

    def go(self, tab, name):
        """A navigation of the tab (a new document, unless the page is an SPA step of the same one)."""
        tab.page = name
        if not self.pages[name].get('spa'):
            tab.n += 1
            tab.values, tab.errors = {}, 0
            if self.on_event:
                self.on_event('event.navigation', {'target_id': tab.target, 'frame_id': tab.target,
                                                   'url': self.pages[name]['origin'] + '/' + name, 'loader_id': tab.loader})

    def _fields(self, tab):
        page = self.pages[tab.page]
        out = []
        for f in page.get('fields', []):
            frame = f['frame'] or tab.target
            out.append({'target_id': tab.target, 'frame_id': frame, 'origin': f['origin'] or page['origin'],
                        'loader_id': tab.loader if frame == tab.target else 'LF-' + frame + '-' + str(tab.n),
                        # The address Chromium reached the frame's document at (the engine's document responses).
                        'remote_address': f.get('address', page.get('address')),
                        # The usual fake HTTPS document was observed with a valid certificate; certificate tests
                        # explicitly provide unknown, pending or error observations instead.
                        'certificate_error': f.get('certificate_error', page.get('certificate_error', False)),
                        'host_target_id': tab.target, 'backend_node_id': f['node'], 'kind': f['kind'], 'reasons': [],
                        'attributes': dict(f.get('attributes') or {}), 'visible': f['visible'], 'enabled': f['enabled'], 'form_index': f['form'],
                        'max_length': f['max_length'], 'form_method': f.get('form_method', 'post'),
                        'form_target': f.get('form_target', '_self'),
                        **({'transparent_otp': True} if f.get('transparent_otp') is True else {}),
                        **{k: True for k in ('dialog', 'dialog_code') if f.get(k) is True},
                        **({'dialog_index': f['dialog_index']} if 'dialog_index' in f else {})})
        return out

    def _find(self, params, refuse):
        tab = self.tabs.get(params['target_id'])
        if tab is None:
            refuse('target_gone')
        f = next((f for f in self._fields(tab) if f['frame_id'] == params['frame_id']
                  and f['backend_node_id'] == params['backend_node_id']), None)
        if f is None or f['loader_id'] != params['loader_id']:
            refuse('navigated')
        if f['origin'] != params['expected_origin']:
            refuse('origin_mismatch')
        if not f['visible'] or not f['enabled']:
            refuse('hidden')
        return tab, f

    async def handle(self, method, params):
        self.calls.append(method)
        hook = self.hooks.get(method)
        if hook is not None:
            out = hook(params)
            if asyncio.iscoroutine(out):
                out = await out
            if out is not None:
                return out

        def refuse(code):
            raise EngineError(-32001, code, {'refusal': code})
        if method == 'engine.init':
            return {'browser_version': '154.0.8037.97', 'engine_version': '0.1.0', 'playwright_mcp': '0.0.83'}
        if method == 'engine.status':
            return {'state': 'connected', 'targets': [{'target_id': t, 'type': 'page', 'title': '',
                                                       'url': self.pages[tab.page]['origin'] + '/' + tab.page}
                                                      for t, tab in self.tabs.items()]}
        if method == 'page.dialogs':
            return {'dialogs': []}
        if method in ('mcp.open', 'mcp.close'):
            return {'session': params.get('session')}
        if method == 'mcp.message':
            m = params['message']
            if 'id' not in m:
                return {'response': None}
            result = ({'tools': [{'name': 'browser_snapshot', 'description': 's', 'inputSchema': {'type': 'object'}}]}
                      if m.get('method') == 'tools/list' else {'protocolVersion': '2025-06-18', 'capabilities': {}})
            return {'response': {'jsonrpc': '2.0', 'id': m['id'], 'result': result}}
        if method == 'cdp.send':
            return {'result': {'histograms': []}}
        if method == 'page.observe':
            tab = self.tabs.get(params['target_id']) or refuse('target_gone')
            return {'target_id': tab.target, 'loader_id': tab.loader, 'origin': self.pages[tab.page]['origin']}
        if method == 'page.typed_password':
            # Whether a password field of the tab holds a value (the owner typed one): a yes or no, never the value.
            tab = self.tabs.get(params['target_id']) or refuse('target_gone')
            return {'target_id': tab.target, 'loader_id': tab.loader, 'typed': tab.typed}
        if method == 'ext.list':
            return {'extensions': [dict(e) for e in self.extensions]}
        if method == 'page.frames':
            tab = self.tabs.get(params['target_id']) or refuse('target_gone')
            frames = [{'frame_id': tab.target, 'parent_frame_id': None, 'security_origin': self.pages[tab.page]['origin'],
                       'loader_id': tab.loader, 'host_target_id': tab.target}]
            for f in self._fields(tab):
                if f['frame_id'] != tab.target and f['frame_id'] not in [x['frame_id'] for x in frames]:
                    frames.append({'frame_id': f['frame_id'], 'parent_frame_id': tab.target, 'security_origin': f['origin'],
                                   'loader_id': f['loader_id'], 'host_target_id': tab.target})
            return {'target_id': tab.target, 'frames': frames}
        if method == 'page.login_fields':
            tab = self.tabs.get(params['target_id']) or refuse('target_gone')
            page = self.pages[tab.page]
            return {'target_id': tab.target, 'loader_id': tab.loader, 'origin': page['origin'],
                    'fields': self._fields(tab),
                    'signals': {'error_count': tab.errors, 'captcha': False, 'passkey': False, 'device_approval': False,
                                'signed_in': False, 'ready': True, **page.get('signals', {})}}
        if method == 'page.fill_secret':
            tab, f = self._find(params, refuse)
            spec = next(x for x in self.pages[tab.page]['fields'] if x['node'] == f['backend_node_id'])
            if spec.get('truncate'):
                # The field keeps only the start of the value (a maxlength); the engine answers not_filled.
                tab.values[(f['frame_id'], f['backend_node_id'])] = params['value'][:spec['truncate']]
                refuse('not_filled')
            tab.values[(f['frame_id'], f['backend_node_id'])] = params['value']
            self.fills.append((tab.target, f['frame_id'], f['backend_node_id'], f['kind'], params['value']))
            return {'filled': True, 'origin': f['origin'], 'frame_id': f['frame_id']}
        if method == 'page.clear_field':
            tab, f = self._find(params, refuse)
            tab.values.pop((f['frame_id'], f['backend_node_id']), None)
            tab.cleared.append(f['backend_node_id'])
            return {'cleared': True}
        if method == 'page.submit':
            tab, f = self._find(params, refuse)
            page = self.pages[tab.page]
            if tab.background and page.get('no_control'):
                refuse('background_tab')
            self.submits.append((tab.target, tab.page, f['backend_node_id'], dict(tab.values)))
            outcome = page['submit'](self, tab, f['backend_node_id']) if callable(page.get('submit')) else page.get('submit')

            def apply():
                if outcome == 'error':
                    tab.errors += 1
                elif outcome is not None:
                    self.go(tab, outcome)
            if page.get('delay'):
                asyncio.get_running_loop().call_later(page['delay'], apply)
            else:
                apply()
            return {'submitted': True, 'method': 'control' if tab.background else 'enter',
                    **({'get_stopped': True} if page.get('get_stopped') else {})}
        raise EngineError(-32601, 'method not found')


class FakeEngineProcess:
    """The engine process as its pipe behaves: each request runs on its own, so a caller whose wait times out does not
    stop it (the engine goes on with it, VIEWER-1); only the process ending (kill) does, and its callers then get
    EngineUnavailable. Killed, it exits a moment later, as a process does (EXIT_DELAY)."""

    EXIT_DELAY = 0.05

    def __init__(self, site):
        self.site, self.closed, self.pid = site, False, 4242
        self._exit = None
        self.running: set = set()        # requests the engine is doing now

    async def start(self):
        self._exit = asyncio.Event()

    async def call(self, method, params=None, timeout=60.0):
        if self.closed:
            raise EngineUnavailable('gone')
        task = asyncio.ensure_future(self.site.handle(method, params or {}))
        self.running.add(task)
        task.add_done_callback(self.running.discard)
        task.add_done_callback(lambda t: t.cancelled() or t.exception())       # retrieved when nobody waits
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout)
        except asyncio.CancelledError:
            if task.cancelled() and self.closed:
                raise EngineUnavailable('gone', sent=True) from None
            raise

    async def wait(self):
        await self._exit.wait()
        return 0

    @property
    def exited(self) -> bool:
        return self._exit is not None and self._exit.is_set()

    def kill(self):
        self.closed = True
        for task in list(self.running):          # the process is gone: so is whatever it was doing
            task.cancel()
        if self._exit and not self._exit.is_set():
            asyncio.get_running_loop().call_later(self.EXIT_DELAY, self._exit.set)

    async def shutdown(self, timeout=10.0):
        self.kill()


def correct(site, tab, node, want=PASSWORD, ok='home', bad='error'):
    """The site checks the password it was given (a submit of the password field)."""
    return ok if want in tab.values.values() else bad


PAGES = {
    # A: one form; a right password leaves for /home.
    'login': {'origin': A, 'fields': [field(10, 'username'), field(11, 'password')], 'submit': correct},
    'home': {'origin': A, 'fields': [], 'signals': {'signed_in': True}},
    # A: username first (a new document per step).
    'user-step': {'origin': A, 'fields': [field(20, 'username')], 'submit': 'pass-step'},
    'pass-step': {'origin': A, 'fields': [field(21, 'username', enabled=False), field(22, 'password')],
                  'submit': lambda site, tab, node: correct(site, tab, node, bad='pass-step-again')},
    'pass-step-again': {'origin': A, 'fields': [field(23, 'password')], 'submit': 'home'},
    # A: username first in one document (an SPA).
    'spa-user': {'origin': A, 'fields': [field(30, 'username')], 'submit': 'spa-pass'},
    'spa-pass': {'origin': A, 'spa': True, 'fields': [field(30, 'username'), field(31, 'password')], 'submit': correct},
    # C signs in through the identity provider B: C asks the username, B the password, back to C.
    'sso-start': {'origin': C, 'fields': [field(40, 'username')], 'submit': 'idp-login'},
    'idp-login': {'origin': B, 'fields': [field(41, 'username', enabled=False), field(42, 'password')],
                  'submit': lambda site, tab, node: 'sso-home' if IDP_PASSWORD in tab.values.values() else 'error'},
    'sso-home': {'origin': C, 'fields': []},
    # C asking for a password of its own (an SSO account has none).
    'sso-password': {'origin': C, 'fields': [field(43, 'username'), field(44, 'password')], 'submit': 'sso-home'},
    # A embeds a login form from F.
    'framed': {'origin': A, 'fields': [field(50, 'username', frame='FRAME-F', origin=F),
                                       field(51, 'password', frame='FRAME-F', origin=F)], 'submit': 'home'},
    # A: password, then a one-time code.
    'login-2fa': {'origin': A, 'fields': [field(60, 'username'), field(61, 'password')], 'submit': 'code'},
    'code': {'origin': A, 'fields': [field(62, 'code', max_length=7)],
             'submit': lambda site, tab, node: 'home' if CODE in tab.values.values() else 'code-again'},
    'code-again': {'origin': A, 'fields': [field(63, 'code')], 'submit': 'home'},
    'boxes': {'origin': A, 'fields': [field(70 + i, 'code', max_length=1) for i in range(7)],
              'submit': lambda site, tab, node: 'home' if ''.join(tab.values.get((tab.target, 70 + i), '')
                                                                  for i in range(7)) == CODE else 'error'},
    'login-stuck-code': {'origin': A, 'fields': [field(64, 'username'), field(65, 'password')], 'submit': 'stuck-code'},
    'stuck-code': {'origin': A, 'fields': [field(66, 'code')], 'submit': None},
    # T: password, then a code TOTP answers.
    'totp-login': {'origin': T, 'fields': [field(80, 'username'), field(81, 'password')], 'submit': 'totp-code'},
    'totp-code': {'origin': T, 'fields': [field(82, 'code')],
                  'submit': lambda site, tab, node: 'totp-home' if '246810' in tab.values.values() else 'error'},
    'totp-home': {'origin': T, 'fields': []},
    # A: a passkey prompt after the password.
    'login-passkey': {'origin': A, 'fields': [field(90, 'username'), field(91, 'password')], 'submit': 'passkey'},
    'passkey': {'origin': A, 'fields': [], 'signals': {'passkey': True}},
    # A: an error on the same document; nothing happens; a slow site.
    'login-error': {'origin': A, 'fields': [field(100, 'username'), field(101, 'password')], 'submit': 'error'},
    'login-silent': {'origin': A, 'fields': [field(102, 'username'), field(103, 'password')], 'submit': None},
    'login-slow': {'origin': A, 'fields': [field(104, 'username'), field(105, 'password')], 'submit': 'home', 'delay': 0.3},
    'login-no-control': {'origin': A, 'fields': [field(108, 'username'), field(109, 'password')], 'submit': 'home',
                         'no_control': True},
    # Review findings (R1, R2, R5, R10).
    'login-short': {'origin': A, 'fields': [field(120, 'username'), field(121, 'password', truncate=8)], 'submit': 'home'},
    'spa2-login': {'origin': A, 'fields': [field(122, 'username'), field(123, 'password')], 'submit': 'spa2-code'},
    'spa2-code': {'origin': A, 'spa': True, 'no_control': True,
                  'fields': [field(123, 'password', visible=False), field(124, 'code')], 'submit': 'home'},
    'login-locked': {'origin': A, 'fields': [field(125, 'username'), field(126, 'password')], 'submit': 'locked'},
    'locked': {'origin': A, 'fields': [], 'signals': {'error_count': 3}},
    'login-away': {'origin': A, 'fields': [field(127, 'username'), field(128, 'password')], 'submit': 'evil-home'},
    'evil-home': {'origin': EVIL, 'fields': []},
    'signup-first': {'origin': A, 'fields': [
        field(130, 'username', form=0), field(131, 'password', form=0, attributes={'autocomplete': 'new-password'}),
        field(132, 'username', form=1), field(133, 'password', form=1, attributes={'autocomplete': 'current-password'})],
        'submit': lambda site, tab, node: 'home' if node == 133 and PASSWORD in tab.values.values() else 'error'},
    'change-password': {'origin': A, 'fields': [field(134, 'password', form=0), field(135, 'password', form=0)],
                        'submit': 'home'},
    'login-sso-only': {'origin': A, 'fields': [field(106, 'username'), field(107, 'password')], 'submit': 'home'},
    'elsewhere': {'origin': EVIL, 'fields': [field(110, 'username'), field(111, 'password')], 'submit': 'home'},
    'blank': {'origin': A, 'fields': []},
    # A: a form that sends its fields in the URL (method GET), which the history keeps (DELTAB-4).
    'login-get': {'origin': A, 'fields': [field(150, 'username', form_method='get'), field(151, 'password', form_method='get')],
                  'submit': 'home'},
    'user-step-get': {'origin': A, 'fields': [field(152, 'username')], 'submit': 'pass-step-get'},
    'pass-step-get': {'origin': A, 'fields': [field(153, 'password', form_method='get')], 'submit': 'home'},
    # FINALB-9: a form that names no method, which the page's own script sends (a single-page login).
    'login-unset': {'origin': A, 'fields': [field(154, 'username', form_method='unset'),
                                            field(155, 'password', form_method='unset')], 'submit': correct},
    # VIEWER2-1: a form the page seemed to send itself, whose native GET submission CE's guard stopped.
    'login-stopped': {'origin': A, 'fields': [field(158, 'username', form_method='unset'),
                                              field(159, 'password', form_method='unset')], 'get_stopped': True},
    # FINALB-8: a form whose response opens in a window it names (target="result"), which may already exist.
    'login-named': {'origin': A, 'fields': [field(156, 'username', form_target='other'),
                                            field(157, 'password', form_target='other')], 'submit': 'home'},
    # PES #149: a site one account lists, a production https site, a history entry that works where the Default does
    # not, and devices on the owner's network over plain http (their address as Chromium reports it).
    'solo-login': {'origin': SOLO, 'fields': [field(160, 'username'), field(161, 'password')], 'submit': correct},
    'app-login': {'origin': APP, 'fields': [field(162, 'username'), field(163, 'password')], 'submit': correct},
    'second-login': {'origin': A, 'fields': [field(164, 'username'), field(165, 'password')],
                     'submit': lambda site, tab, node: correct(site, tab, node, want=SECOND)},
    'lan-login': {'origin': LAN, 'address': '192.168.99.20', 'fields': [field(170, 'username'), field(171, 'password')],
                  'submit': lambda site, tab, node: correct(site, tab, node, ok='lan-home')},
    'lan-home': {'origin': LAN, 'address': '192.168.99.20', 'fields': [], 'signals': {'signed_in': True}},
    'lan-error': {'origin': LAN, 'address': '192.168.99.20', 'fields': [field(172, 'username'), field(173, 'password')],
                  'submit': 'error'},
    'lan-code': {'origin': LAN, 'address': None, 'fields': [field(174, 'code')], 'submit': 'lan-home'},
    'nas-login': {'origin': NAS, 'address': 'fd12:3456::7', 'fields': [field(175, 'username'), field(176, 'password')],
                  'submit': lambda site, tab, node: correct(site, tab, node, ok='nas-home')},
    'nas-home': {'origin': NAS, 'fields': [], 'signals': {'signed_in': True}},
    'lan-framed': {'origin': LAN, 'address': '192.168.99.20', 'submit': 'lan-home', 'fields': [
        field(177, 'username', frame='FRAME-NAS', origin=NAS, address='203.0.113.50'),
        field(178, 'password', frame='FRAME-NAS', origin=NAS, address='203.0.113.50')]},
    # Sites the extension's tests sign up on (a new account is saved for them).
    'shop': {'origin': 'https://shop.example.test', 'fields': [field(140, 'username'), field(141, 'password')]},
    'local-dev': {'origin': 'http://localhost:5173', 'fields': [field(142, 'username'), field(143, 'password')]},
}


class World:
    """A controller with the scripted site, the fake vault and the fake relay, in a short temporary folder."""

    def __init__(self, tabs=None):
        self.t = tempfile.TemporaryDirectory(prefix='ceb')
        self.d = pathlib.Path(self.t.name)
        self.home = self.d / 'home'
        for sub in ('Downloads/om-browser', '.local/state'):
            (self.home / sub).mkdir(parents=True)
        self.config = Config(cert_window_reader=lambda: ([], 0.0), state=self.home / '.local/state/om-browser', downloads=self.home / 'Downloads/om-browser',
                             home=self.home, guide=ROOT / 'kit/browser/guide.md', relay_socket=self.d / 'relay.sock')
        self.site = Site(PAGES, tabs or {'T1': 'login'})
        self.vault = FakeVault()
        self.relay = FakeRelay()
        self.logs, self.results, self.n = [], [], 0
        self.acct = self.vault.add('/web/example/demo/', [A], label='Demo')
        self.idp = self.vault.add('/web/idp/demo/', [B], password=IDP_PASSWORD, label='IdP')
        # An SSO account as the vault holds one: auth sso, no local password, its identity provider's account.
        self.sso = self.vault.add('/web/sso/demo/', [C], password=None, auth='sso', idp=self.idp['id'], label='SSO app')
        self.framed = self.vault.add('/web/framed/demo/', [A, F], label='Framed')
        self.totp = self.vault.add('/web/totp/demo/', [T], totp_auto=True, totp=True, label='Totp')
        self.passkey = self.vault.add('/web/passkey/demo/', [A], password=None, auth='passkey', label='Passkey only')
        self.peer_kind = {}

    async def start(self, listen=False):
        self.ctl = server.Controller(self.config, relay=self.relay, broker=Broker(self.vault.call), spawn=self.site.spawn,
                                     desktop=FakeDesktop(), log_fn=self.logs.append, peer_factory=self._peer)
        socks = []
        if listen:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.bind(str(self.d / 'c.sock'))
            sock.listen(8)
            sock.setblocking(False)
            socks = [sock]
        self.task = asyncio.get_running_loop().create_task(self.ctl.run(socks, signals=False))
        # Ready once connected and the engine's tools were read, as the controller Harness waits.
        await self.until(lambda: self.ctl.engine.state == 'connected'
                         and self.ctl.engine_tools)
        return self.ctl

    def _peer(self, sock):
        from test_browser_controller import FakePeer
        return FakePeer(pathlib.Path(sock.getpeername()).name.rsplit('-', 1)[0], self)

    peer_gone = False

    async def stop(self):
        # A takeover can have queued clipboard children. Finish their calls before shutdown
        # cancels controller tasks, including subprocess creation still awaiting its transport.
        await self.until(lambda: not self.ctl.control.pending)
        self.ctl.stop()
        await asyncio.wait_for(self.task, 15)
        await asyncio.gather(*self.ctl._tasks, return_exceptions=True)
        self.t.cleanup()

    async def until(self, cond, timeout=10.0):
        deadline = time.monotonic() + timeout
        while not cond():
            if time.monotonic() > deadline:
                raise AssertionError('timed out waiting')
            await asyncio.sleep(0.001)

    def session(self, kind='orca_agent') -> Session:
        self.n += 1
        session = Session('s' + kind + str(self.n), P(kind))
        self.ctl.sessions[session.id] = session
        return session

    async def login(self, session, wait_s=10, **args):
        result = await self.ctl.logins.tool(session, {'wait_s': wait_s, **args})
        self.results.append(result)
        return result

    def start_login(self, session, **args):
        return asyncio.get_running_loop().create_task(self.login(session, **args))

    def running(self, session):
        return next(x for x in self.ctl.logins.items.values() if x.session is session)

    async def deliver(self, kind, value=None, decision=None, wait=None):
        wait = wait or next(w for w in self.ctl.auth.waits.values() if w.state == 'pending' and w.kind == kind)
        reply = await self.ctl.auth.deliver({'v': 1, 'op': 'auth.deliver', 'request_id': wait.request_id, 'kind': kind,
                                             'value': value, 'decision': decision, 'update_id': 4242})
        self.results.append(reply)
        return reply

    async def pending(self, kind, count=1):
        await self.until(lambda: len([w for w in self.ctl.auth.waits.values()
                                      if w.state == 'pending' and w.kind == kind]) >= count)
        return [w for w in self.ctl.auth.waits.values() if w.state == 'pending' and w.kind == kind]

    def filled(self, tab='T1'):
        return [(f[3], f[4]) for f in self.site.fills if f[0] == tab]

    def nowhere(self, test, *values):
        """None of the values is anywhere but the site's fields: results, status, events, the journal, the state folder,
        the controller's log, the relay's prompts and the vault's request log."""
        blobs = {'results': json.dumps(self.results), 'status': json.dumps(self.ctl.status()),
                 'events': json.dumps(list(self.ctl.control.events.items)), 'logs': '\n'.join(self.logs),
                 'relay': json.dumps(self.relay.requests), 'vault': json.dumps(self.vault.calls),
                 'logins': json.dumps([x.result() for x in self.ctl.logins.items.values()]),
                 'waits': repr([w.describe() for w in self.ctl.auth.waits.values()])}
        for path in self.config.state.rglob('*'):
            if path.is_file():
                blobs[str(path)] = path.read_text(errors='replace')
        for value in values:
            for name, blob in blobs.items():
                test.assertNotIn(value, blob, name)


def run(coro):
    return asyncio.run(coro)


class Case(unittest.TestCase):
    def setUp(self):
        # Scripted pages answer immediately. Keep every stable look and expiry branch, with
        # test-scale polling/deadlines; a fake engine exit still happens on a later loop turn.
        for name, value in (('POLL', 0.001), ('STEP_TIMEOUT', 0.08), ('SETTLE_TIMEOUT', 0.08), ('FLOW_WAIT', 1.0)):
            self.enterContext(patch.object(login, name, value))
        self.enterContext(patch.object(FakeEngineProcess, 'EXIT_DELAY', 0))

    def world(self, body, tabs=None, listen=False):
        async def go():
            w = World(tabs)
            await w.start(listen=listen)
            try:
                await body(w)
            finally:
                await w.stop()
        run(go())


# ======================================================================================================
# Outcomes
# ======================================================================================================

class LoginTests(Case):
    def test_the_owner_logs_in_without_a_question_and_only_the_page_says_it_worked(self):
        async def body(w):
            r = await w.login(w.session('owner'), account=w.acct['id'], tab='T1', task_label='check the dashboard')
            self.assertEqual((r['outcome'], r['signal']), ('success', 'signed_in'))
            self.assertNotIn('approval', r)
            [default] = w.vault.entries('/web/example/demo/')
            self.assertEqual(r['entry'], {'id': default, 'default': True}, 'the result names the entry used')
            self.assertEqual(w.filled(), [('username', USERNAME), ('password', PASSWORD)])
            self.assertEqual([x['step'] for x in r['steps']], ['username', 'password', 'submit'])
            self.assertEqual(w.relay.asked(), [], 'the owner is never asked')
            fills = [c for c in w.vault.calls if c['operation'] == 'pm.fill']
            self.assertEqual([(c['field'], c['origin'], c['alias'], c['account'], c['on_behalf']) for c in fills],
                             [('USERNAME', A, DEV, '/web/example/demo/', 'owner'),
                              ('PASSWORD', A, DEV, '/web/example/demo/', 'owner')])
            self.assertTrue(all('entry' not in c for c in fills), 'no entry named: the vault gives the Default')
            self.assertIsNone(w.ctl.control.flow, 'the flow ended')
            journal = (w.config.state / 'journal.jsonl').read_text()
            self.assertIn('"op": "login"', journal)
            self.assertIn('"outcome": "success"', journal)
            w.nowhere(self, PASSWORD)
        self.world(body)

    def test_every_principal_logs_in_with_the_default_and_nobody_is_asked(self):
        # R10, OD3: no approval wait for the owner, Hermes, Orca agents or coding workers; Hermes needs no auth.source.
        async def body(w):
            [default] = w.vault.entries('/web/example/demo/')
            for n, kind in enumerate(('owner', 'hermes', 'orca_agent', 'coding_worker')):
                with self.subTest(kind=kind):
                    w.site.tabs['T1'] = Tab('T1', 'login')
                    seq = w.ctl.control.events.seq
                    await w.until(lambda: len(w.vault.login_results) == n)     # the last login's record went first
                    asked = len(w.vault.calls)
                    r = await w.login(w.session(kind), account=w.acct['id'], tab='T1', task_label='review PR 12')
                    self.assertEqual((r['outcome'], r['signal'], r['entry']),
                                     ('success', 'signed_in', {'id': default, 'default': True}))
                    self.assertEqual({k for k in r if k in ('approval', 'verified_source', 'source_refused')}, set())
                    states = [e['state'] for e in w.ctl.control.events.since(seq, ['login'])]
                    self.assertNotIn('waiting_approval', states)
                    self.assertEqual({c['on_behalf'] for c in w.vault.calls[asked:]}, {kind},
                                     'every vault request names the requester')
            await w.until(lambda: len(w.vault.login_results) == 4)
            self.assertEqual([(r[3], r[4]) for r in w.vault.login_results],
                             [('success', k) for k in ('owner', 'hermes', 'orca_agent', 'coding_worker')])
            self.assertEqual(w.relay.requests, [], 'nobody was asked anything, and no auth.source was sent')
            self.assertEqual(w.ctl.auth.waits, {}, 'no wait was ever registered')
            w.nowhere(self, PASSWORD)
        self.world(body)

    def test_username_first_across_two_documents_and_in_one(self):
        async def body(w):
            r = await w.login(w.session('owner'), account=w.acct['id'], tab='T1', task_label='t')
            self.assertEqual(r['outcome'], 'success')
            self.assertEqual(w.filled(), [('username', USERNAME), ('password', PASSWORD)])
            self.assertEqual([x['step'] for x in r['steps']], ['username', 'submit', 'password', 'submit'])
            r = await w.login(w.session('owner'), account=w.acct['id'], tab='T2', task_label='t')
            self.assertEqual(r['outcome'], 'success')
            self.assertEqual(w.filled('T2'), [('username', USERNAME), ('username', USERNAME), ('password', PASSWORD)])
            self.assertEqual(w.site.tabs['T2'].n, 2, 'one document for both steps, then home')
        self.world(body, tabs={'T1': 'user-step', 'T2': 'spa-user'})

    def test_a_provider_redirect_to_the_enrolled_identity_provider(self):
        async def body(w):
            r = await w.login(w.session('owner'), account=w.sso['id'], tab='T1', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('success', 'left_login'))
            fills = [(c['account'], c['field'], c['origin']) for c in w.vault.calls if c['operation'] == 'pm.fill']
            self.assertEqual(fills, [('/web/sso/demo/', 'USERNAME', C), ('/web/idp/demo/', 'PASSWORD', B)])
            self.assertEqual(w.filled(), [('username', USERNAME), ('password', IDP_PASSWORD)])
        self.world(body, tabs={'T1': 'sso-start'})

    def test_pm4_an_sso_account_without_a_local_password_signs_in_through_its_provider(self):
        # PM-4: auth sso, no local PASSWORD and a same-environment idp_account start their username and redirect steps;
        # a password is read only from the account whose frame asks for one (the provider's, on the provider's page).
        async def body(w):
            held = w.vault.accounts[(DEV, '/web/sso/demo/')]
            self.assertEqual((held['record']['auth'], w.vault.password(held)), ('sso', None), 'no invented local password')
            owner = w.session('owner')
            r = await w.login(owner, account=w.sso['id'], tab='T1', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('success', 'left_login'))
            fills = [(c['account'], c['field'], c['origin']) for c in w.vault.calls if c['operation'] == 'pm.fill']
            self.assertEqual(fills, [('/web/sso/demo/', 'USERNAME', C), ('/web/idp/demo/', 'PASSWORD', B)])
            # The SSO account's own page asking for a password: refused before anything is filled, its username neither.
            asked = len(w.vault.calls)
            r = await w.login(owner, account=w.sso['id'], tab='T2', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('refused', 'no_password'))
            self.assertEqual(w.filled('T2'), [])
            self.assertFalse([c for c in w.vault.calls[asked:] if c['operation'] == 'pm.fill'])
            # Without a provider account in the same environment it does not start.
            prod_idp = w.vault.add('/web/idp/prod/', [B], alias='password-manager', password=IDP_PASSWORD, label='Prod IdP')
            for idp in (prod_idp['id'], str(uuid.uuid4())):
                held['record']['idp_account'] = idp
                w.site.tabs['T1'] = Tab('T1', 'sso-start')
                r = await w.login(owner, account=w.sso['id'], tab='T1', task_label='t')
                self.assertEqual((r['outcome'], r['signal']), ('refused', 'no_provider'))
            # A passkey account still has nothing to fill.
            w.site.tabs['T1'] = Tab('T1', 'login')
            filled = len(w.site.fills)
            r = await w.login(owner, account=w.passkey['id'], tab='T1', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('refused', 'no_password'))
            self.assertEqual(w.site.fills[filled:], [])
            w.nowhere(self, IDP_PASSWORD)
        self.world(body, tabs={'T1': 'sso-start', 'T2': 'sso-password'})

    def test_a_login_form_in_a_frame_is_filled_for_the_frames_own_origin(self):
        async def body(w):
            r = await w.login(w.session('owner'), account=w.framed['id'], tab='T1', task_label='t')
            self.assertEqual(r['outcome'], 'success')
            self.assertEqual([(x['step'], x['origin'], x.get('frame')) for x in r['steps'][:2]],
                             [('username', F, 'frame'), ('password', F, 'frame')])
            self.assertEqual({c['origin'] for c in w.vault.calls if c['operation'] == 'pm.fill'}, {F})
            # The main frame's own account does not list F: nothing of it is filled there.
            w.site.tabs['T1'] = Tab('T1', 'framed')
            r = await w.login(w.session('owner'), account=w.acct['id'], tab='T1', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('no_login_form', 'no_login_field'))
        self.world(body, tabs={'T1': 'framed'})

    def test_a_login_form_that_sends_its_fields_in_the_url_is_never_filled(self):
        # DELTAB-4: a GET form puts the password in the URL, and the browser's history keeps it after the tab closes.
        async def body(w):
            w.ctl.control.takeover('owner')
            w.ctl.control.resume('owner')
            for kind in ('owner', 'hermes', 'orca_agent'):
                with self.subTest(kind=kind):
                    result = await w.login(w.session(kind), account=w.acct['id'], tab='T1', task_label='check a GET form')
                    self.assertEqual((result['outcome'], result['signal']), ('refused', 'get_form'), result)
            self.assertEqual(w.relay.asked(), [], 'nobody is asked to approve a login CE will not fill')
            self.assertEqual((w.site.fills, w.site.submits), ([], []))
            self.assertFalse([c for c in w.vault.calls if c['operation'] == 'pm.fill'], 'no value was even asked for')
            # A password step reached after a username step is checked too.
            w.site.tabs['T1'] = Tab('T1', 'user-step-get')
            result = await w.login(w.session('owner'), account=w.acct['id'], tab='T1', task_label='a GET password step')
            self.assertEqual((result['outcome'], result['signal']), ('refused', 'get_form'), result)
            self.assertEqual([f[3] for f in w.site.fills], ['username'], 'the password was never filled')
            self.assertEqual([c['field'] for c in w.vault.calls if c['operation'] == 'pm.fill'], ['USERNAME'])
            w.nowhere(self, PASSWORD)
        self.world(body, tabs={'T1': 'login-get'})

    def test_a_login_form_that_opens_in_a_named_window_is_never_filled_and_one_the_page_sends_is(self):
        # FINALB-8: a form posting into a window it names (one the page opened before) leaves the password in that
        # window's request log, unmarked: refused before anyone is asked. FINALB-9: a form that names no method, which
        # the page's own script sends, is filled.
        async def body(w):
            for kind in ('owner', 'orca_agent'):
                with self.subTest(kind=kind):
                    result = await w.login(w.session(kind), account=w.acct['id'], tab='T1', task_label='a named target')
                    self.assertEqual((result['outcome'], result['signal']), ('refused', 'form_target'), result)
            self.assertEqual(w.relay.asked(), [], 'nobody is asked to approve a login CE will not fill')
            self.assertEqual((w.site.fills, w.site.submits), ([], []))
            self.assertFalse([c for c in w.vault.calls if c['operation'] == 'pm.fill'], 'no value was even asked for')
            result = await w.login(w.session('owner'), account=w.acct['id'], tab='T2', task_label='a script login')
            self.assertEqual(result['outcome'], 'success', result)
            self.assertEqual([f[3] for f in w.site.fills], ['username', 'password'])
            w.nowhere(self, PASSWORD)
        self.world(body, tabs={'T1': 'login-named', 'T2': 'login-unset'})

    def test_a_login_whose_get_submission_om_stopped_is_refused_and_emptied(self):
        # VIEWER2-1: a form that names no method, with a submit handler that did not cancel the native submission:
        # CE's guard stopped it (page.submit says get_stopped), so the login ends get_form and empties what it filled.
        async def body(w):
            result = await w.login(w.session('owner'), account=w.acct['id'], tab='T1', task_label='a stopped GET')
            self.assertEqual((result['outcome'], result['signal'], result['cleared_fields']), ('refused', 'get_form', 2),
                             result)
            self.assertIn('OS stopped the submission', result['message'])
            self.assertEqual(w.site.tabs['T1'].values, {}, 'what was filled is emptied')
            w.nowhere(self, PASSWORD)
        self.world(body, tabs={'T1': 'login-stopped'})

    def test_failures_are_what_the_page_shows_and_are_never_retried(self):
        async def body(w):
            w.vault.set_default_value('/web/example/demo/', 'synthetic-wrong-password')
            r = await w.login(w.session('owner'), account=w.acct['id'], tab='T1', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('failure', 'login_form_again'))
            r = await w.login(w.session('owner'), account=w.acct['id'], tab='T2', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('failure', 'error_shown'))
            r = await w.login(w.session('owner'), account=w.acct['id'], tab='T3', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('unknown', 'no_change'))
            self.assertIn('Look at it', r['message'])
            self.assertEqual([x[1] for x in w.site.submits], ['pass-step', 'login-error', 'login-silent'],
                             'one submit each: nothing is retried')
        self.world(body, tabs={'T1': 'pass-step', 'T2': 'login-error', 'T3': 'login-silent'})

    def test_a_background_tab_is_submitted_by_its_forms_control_or_refused_and_cleared(self):
        # Chromium drops key events for a document that loaded in a background tab (seen live): the engine submits
        # such a tab with the form's own control, and refuses background_tab when the form has none.
        async def body(w):
            w.site.tabs['T1'].background = w.site.tabs['T2'].background = True
            owner = w.session('owner')
            r = await w.login(owner, account=w.acct['id'], tab='T1', task_label='t')
            self.assertEqual(r['outcome'], 'success')
            self.assertEqual([x.get('method') for x in r['steps'] if x['step'] == 'submit'], ['control'])
            r = await w.login(owner, account=w.acct['id'], tab='T2', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('refused', 'submit_background_tab'))
            self.assertIn('Bring the tab to the front', r['message'])
            self.assertEqual([x[1] for x in w.site.submits], ['login'], 'nothing was submitted in T2')
            self.assertEqual(sorted(w.site.tabs['T2'].cleared), [108, 109], 'what was filled is emptied')
            self.assertEqual(w.site.tabs['T2'].values, {})
            self.assertEqual(r['cleared_fields'], 2)
            w.nowhere(self, PASSWORD, USERNAME)
        self.world(body, tabs={'T1': 'login', 'T2': 'login-no-control'})

    def test_a_slow_site_is_waited_for_and_a_signed_in_tab_needs_nothing(self):
        async def body(w):
            r = await w.login(w.session('owner'), account=w.acct['id'], tab='T1', task_label='t')
            self.assertEqual(r['outcome'], 'success')
            await w.until(lambda: w.vault.login_results)         # the success is recorded for its entry
            calls = len(w.vault.calls)
            orca = w.session('orca_agent')
            r = await w.login(orca, account=w.acct['id'], tab='T2', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('signed_in', 'signed_in'))
            r = await w.login(orca, account=w.acct['id'], tab='T3', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('no_login_form', 'no_login_field'))
            self.assertEqual(len(w.vault.calls), calls, 'a tab with no login field never reaches the vault')
            self.assertEqual(w.relay.asked(), [], 'nor the owner')
        with patch.dict(PAGES, {'login-slow': dict(PAGES['login-slow'], delay=0.02)}):
            self.world(body, tabs={'T1': 'login-slow', 'T2': 'home', 'T3': 'blank'})


# ======================================================================================================
# Approvals, waits and their ends
# ======================================================================================================

class CodeOnlyTests(Case):
    ORIGIN = 'https://console.example.test:8443'

    def add_page(self, w, **extra):
        w.site.pages = {**w.site.pages, 'code-only': {
            'origin': self.ORIGIN, 'fields': [field(901, 'code')], 'signals': {'code_only': 901},
            'submit': 'code-only-home', **extra,
        }, 'code-only-home': {'origin': self.ORIGIN, 'fields': [], 'signals': {'signed_in': True}}}
        for tab in w.site.tabs.values():
            if tab.page == 'blank':
                tab.page = 'code-only'

    def test_without_an_account_only_the_bound_telegram_reply_can_fill_the_tab_once(self):
        async def body(w):
            self.add_page(w)
            task = w.start_login(w.session(), tab='T1', task_label='reauthorize')
            [wait] = await w.pending('code')
            self.assertEqual(w.relay.asked('code')[0]['origin'], self.ORIGIN)
            self.assertEqual(await facade.UiFacade(w.ctl).auth_waits(), [])
            with self.assertRaises(Refused) as refused:
                await facade.UiFacade(w.ctl).submit_auth_input(wait.request_id, CODE)
            self.assertEqual(refused.exception.code, 'refused')
            self.assertEqual(wait.state, 'pending')
            self.assertEqual(await w.deliver('code', value=CODE, wait=wait), {'ok': True})
            self.assertEqual((await w.deliver('code', value=CODE, wait=wait))['code'], 'not_pending')
            result = await task
            self.assertEqual((result['outcome'], result['account']), ('success', None))
            self.assertEqual(w.filled(), [('code', CODE)])
            self.assertEqual(w.filled('T2'), [])
            self.assertEqual(len(w.site.submits), 1)
            self.assertIsNone(wait.future)
            w.nowhere(self, CODE)
        self.world(body, tabs={'T1': 'blank', 'T2': 'blank'})

    def test_the_telegram_reply_can_outlast_the_callers_idle_lease_and_fills_once(self):
        async def body(w):
            self.add_page(w)
            clock = w.ctl.control.clock = Clock()
            session = w.session()
            w.ctl.control.acquire(session, 'Neon sign-in')
            lease = w.ctl.control.lease
            epoch = w.ctl.control.epoch
            task = w.start_login(session, tab='T1', task_label='reauthorize')
            [wait] = await w.pending('code')
            clock.now = lease.expires + 1
            w.ctl.control.tick()
            self.assertEqual(await w.deliver('code', value=CODE, wait=wait), {'ok': True})
            self.assertEqual((await task)['outcome'], 'success')
            self.assertEqual(w.ctl.control.epoch, epoch)
            self.assertEqual(w.filled(), [('code', CODE)])
            self.assertEqual(len(w.site.submits), 1)
            self.assertEqual((await w.deliver('code', value=CODE, wait=wait))['code'], 'not_pending')
            self.assertIsNone(w.ctl.control.flow)
            self.assertIs(w.ctl.control.lease, lease)
            self.assertFalse(lease.flow)
            w.nowhere(self, CODE)
        self.world(body, tabs={'T1': 'blank'})

    def test_the_code_only_wait_releases_its_flow_and_new_lease_on_exit(self):
        for exit_kind, expected in (
            ('success', ('success', 'signed_in')),
            ('decline', ('declined', 'code_cancelled')),
            ('expired', ('expired', 'code_expired')),
            ('invalid', ('invalid_code', 'code_length')),
            ('takeover', ('cancelled', 'takeover')),
            ('stop', ('cancelled', 'stop')),
            ('disconnected', ('cancelled', 'requester_gone')),
            ('navigated', ('invalidated', 'navigated')),
            ('relay_down', ('challenge', 'relay_unavailable')),
        ):
            with self.subTest(exit_kind=exit_kind):
                async def body(w):
                    self.add_page(w)
                    session = w.session()
                    w.relay.down = exit_kind == 'relay_down'
                    task = w.start_login(session, tab='T1', task_label='reauthorize')
                    if not w.relay.down:
                        [wait] = await w.pending('code')
                        self.assertIs(w.ctl.control.flow.session, session)
                        self.assertEqual(w.ctl.control.flow.target_id, 'T1')
                        self.assertTrue(w.ctl.control.lease.flow)
                        if exit_kind == 'expired':
                            w.ctl.auth.wall = lambda: wait.expires + 1
                            w.ctl.auth.expire()
                        elif exit_kind == 'takeover':
                            w.ctl.control.takeover('owner')
                        elif exit_kind == 'stop':
                            w.ctl.control.stop_agents('owner')
                        elif exit_kind == 'disconnected':
                            w.ctl.session_closed(session)
                        elif exit_kind == 'decline':
                            self.assertEqual(await w.deliver('code', decision='decline', wait=wait), {'ok': True})
                        else:
                            if exit_kind == 'navigated':
                                w.site.go(w.site.tabs['T1'], 'elsewhere')
                            await w.deliver('code', value='123' if exit_kind == 'invalid' else CODE, wait=wait)
                    result = await task
                    self.assertEqual((result['outcome'], result['signal']), expected)
                    self.assertIsNone(w.ctl.control.flow)
                    self.assertIsNone(w.ctl.control.lease)
                    self.assertEqual(w.filled(), [('code', CODE)] if exit_kind == 'success' else [])
                    if exit_kind == 'relay_down':
                        changes = [e['change'] for e in w.ctl.control.events.items if e['kind'] == 'control']
                        self.assertIn('flow_started', changes)
                        self.assertIn('flow_ended', changes)
                self.world(body, tabs={'T1': 'blank'})

    def test_the_code_only_login_releases_the_lease_that_replaced_an_expired_one(self):
        async def body(w):
            self.add_page(w)
            control = w.ctl.control
            clock = control.clock = Clock()
            session = w.session()
            control.acquire(session, 'Neon sign-in')
            lease = control.lease
            begin_flow = control.begin_flow

            def begin_after_idle(*args):
                clock.now = lease.expires + 1
                return begin_flow(*args)

            with patch.object(control, 'begin_flow', side_effect=begin_after_idle):
                task = w.start_login(session, tab='T1', task_label='reauthorize')
                [wait] = await w.pending('code')
                self.assertIsNot(control.lease, lease)
                self.assertEqual(await w.deliver('code', decision='decline', wait=wait), {'ok': True})
                self.assertEqual((await task)['outcome'], 'declined')
            self.assertIsNone(control.flow)
            self.assertIsNone(control.lease)
        self.world(body, tabs={'T1': 'blank'})

    def test_a_transparent_otp_uses_the_bound_prompt_and_checks_fill_and_submit(self):
        async def body(w):
            self.add_page(w, fields=[field(901, 'code', transparent_otp=True)])
            bound = []

            def observe(params):
                bound.append((params['target_id'], params['expected_origin'], params.get('transparent_otp')))

            w.site.hooks.update({'page.fill_secret': observe, 'page.submit': observe})
            task = w.start_login(w.session(), tab='T1', task_label='reauthorize')
            [wait] = await w.pending('code')
            self.assertEqual(w.relay.asked('code')[0]['origin'], self.ORIGIN)
            self.assertEqual(await w.deliver('code', value=CODE, wait=wait), {'ok': True})
            self.assertEqual((await task)['outcome'], 'success')
            self.assertEqual(bound, [('T1', self.ORIGIN, True), ('T1', self.ORIGIN, True)])
            self.assertEqual(w.filled(), [('code', CODE)])
            w.nowhere(self, CODE)
        self.world(body, tabs={'T1': 'blank'})

    def test_a_transparent_otp_after_a_password_still_requires_the_bound_telegram_reply(self):
        async def body(w):
            code_page = {**w.site.pages['code'], 'fields': [field(62, 'code', transparent_otp=True)],
                         'signals': {'code_only': 62}}
            w.site.pages = {**w.site.pages, 'code': code_page}
            task = w.start_login(w.session(), account=w.acct['id'], tab='T1', task_label='sign in')
            [wait] = await w.pending('code')
            self.assertEqual(w.relay.asked('code')[0]['origin'], A)
            with self.assertRaises(Refused):
                await facade.UiFacade(w.ctl).submit_auth_input(wait.request_id, CODE)
            self.assertEqual(await w.deliver('code', value=CODE, wait=wait), {'ok': True})
            self.assertEqual((await task)['outcome'], 'success')
            self.assertEqual(w.filled()[-1], ('code', CODE))
            w.nowhere(self, PASSWORD, CODE)
        self.world(body, tabs={'T1': 'login-2fa'})

    def test_a_loaded_broker_shell_can_render_its_code_field_after_the_first_read(self):
        async def body(w):
            self.add_page(w, fields=[], signals={'ready': True})
            reads = 0

            def hydrate(params):
                nonlocal reads
                reads += 1
                if reads == 2:
                    self.add_page(w)

            w.site.hooks['page.login_fields'] = hydrate
            task = w.start_login(w.session(), tab='T1', task_label='reauthorize')
            await w.until(lambda: task.done() or w.relay.asked('code'))
            self.assertFalse(task.done(), 'the first empty observation must not finish the login')
            self.assertEqual(len(w.relay.asked('code')), 1)
            self.assertEqual(await w.deliver('code', value=CODE), {'ok': True})
            result = await task
            self.assertEqual((result['outcome'], result['account']), ('success', None))
            self.assertEqual(w.filled(), [('code', CODE)])
            self.assertEqual(len(w.site.submits), 1)
            rows = [r for r in w.ctl.journal.tail() if r.get('op') == 'login.observe']
            self.assertEqual([r['request_id'] for r in rows], [result['login_id']])
            self.assertIn('reads=2', rows[0]['detail'])
            w.nowhere(self, CODE)
        self.world(body, tabs={'T1': 'blank'})

    def test_initial_field_wait_refuses_a_navigation_before_asking_for_a_code(self):
        async def body(w):
            self.add_page(w, fields=[], signals={})
            reads = 0

            def navigate(params):
                nonlocal reads
                reads += 1
                if reads == 2:
                    w.site.go(w.site.tabs['T1'], 'elsewhere')

            w.site.hooks['page.login_fields'] = navigate
            result = await w.login(w.session(), tab='T1', task_label='reauthorize')
            self.assertEqual((result['outcome'], result['signal']), ('invalidated', 'navigated'))
            self.assertEqual(w.relay.asked(), [])
            self.assertEqual(w.vault.calls, [])
        self.world(body, tabs={'T1': 'blank'})

    def test_a_failed_initial_observation_does_not_look_like_an_empty_page(self):
        async def body(w):
            self.add_page(w, fields=[], signals={'observation_incomplete': True})
            result = await w.login(w.session(), tab='T1', task_label='reauthorize')
            self.assertEqual((result['outcome'], result['signal']), ('unknown', 'engine_cdp_error'))
            self.assertEqual(w.relay.asked(), [])
            self.assertEqual(w.vault.calls, [])
        self.world(body, tabs={'T1': 'blank'})

    def test_initial_field_wait_stops_when_browser_control_changes(self):
        import idle_clock

        async def body(w):
            self.add_page(w, fields=[], signals={})
            reads = 0

            def take_over(params):
                nonlocal reads
                reads += 1
                if reads == 2:
                    w.ctl.control.takeover('owner')
                    self.add_page(w)

            w.site.hooks['page.login_fields'] = take_over
            with idle_clock.asleep(asyncio.get_running_loop()):
                result = await w.login(w.session(), tab='T1', task_label='reauthorize')
            self.assertEqual(reads, 2)
            self.assertEqual((result['outcome'], result['signal']), ('cancelled', 'flow_revoked'))
            self.assertEqual(w.relay.asked(), [])
        self.world(body, tabs={'T1': 'blank'})

    def test_initial_field_timeout_checks_control_while_second_read_is_pending(self):
        async def body(w):
            self.add_page(w, fields=[], signals={})
            loop = asyncio.get_running_loop()
            stalled = loop.create_future()
            call, timeout = w.ctl.engine.call, asyncio.timeout
            deadline = timeout(None)
            reads = 0

            async def read(op, params=None, **kwargs):
                nonlocal reads
                if op == 'page.login_fields':
                    reads += 1
                    if reads == 2:
                        if takeover:
                            loop.call_soon(w.ctl.control.takeover, 'owner')
                        deadline.reschedule(loop.time())
                        return await stalled
                return await call(op, params, **kwargs)

            # Drive the real timeout at the pending read, independent of host scheduling.
            def controlled_timeout(delay):
                return deadline if delay == login.SETTLE_TIMEOUT else timeout(delay)

            with patch.object(w.ctl.engine, 'call', read), patch.object(asyncio, 'timeout', controlled_timeout):
                result = await w.login(w.session(), tab='T1', task_label='reauthorize')
            self.assertEqual(reads, 2)
            self.assertTrue(deadline.expired())
            self.assertTrue(stalled.cancelled())
            self.assertEqual((result['outcome'], result['signal']), expected)
            self.assertEqual(w.site.fills, [])
            self.assertEqual(w.site.submits, [])
            self.assertEqual(w.relay.asked(), [])
            self.assertEqual(w.vault.calls, [])

        for takeover, expected in ((True, ('cancelled', 'flow_revoked')), (False, ('no_login_form', 'no_login_field'))):
            with self.subTest(takeover=takeover):
                self.world(body, tabs={'T1': 'blank'})

    def test_a_visible_code_can_use_its_saved_account_if_the_document_stays_loading(self):
        async def body(w):
            self.add_page(w, signals={'ready': False, 'code_only': 901})
            account = w.vault.add('/web/code/demo/', [self.ORIGIN], totp_auto=True, totp=True)
            w.vault.totp_codes = [CODE]
            result = await w.login(w.session(), tab='T1', task_label='reauthorize')
            self.assertEqual((result['outcome'], result.get('totp')), ('success', 'used'))
            self.assertEqual(result['account']['id'], account['id'])
            self.assertEqual([r['operation'] for r in w.vault.calls if r['operation'] != 'pm.accounts'], ['pm.totp'])
            self.assertEqual(w.relay.asked(), [])
            w.nowhere(self, CODE)
        self.world(body, tabs={'T1': 'blank'})

    def test_an_unready_code_page_without_an_account_never_asks_or_fills(self):
        async def body(w):
            self.add_page(w, signals={'ready': False, 'code_only': 901})
            task = w.start_login(w.session(), tab='T1', task_label='reauthorize')
            await w.until(lambda: task.done() or w.relay.asked())
            self.assertEqual(w.relay.asked(), [])
            result = await task
            self.assertEqual((result['outcome'], result['signal']), ('refused', 'no_account'))
            self.assertEqual(w.site.fills, [])
            self.assertEqual(w.site.submits, [])
            self.assertFalse(any(r['operation'] == 'pm.totp' for r in w.vault.calls))
        self.world(body, tabs={'T1': 'blank'})

    def test_initial_field_wait_rejects_a_new_document_at_the_same_origin(self):
        async def body(w):
            self.add_page(w)
            ready_page = w.site.pages['code-only']
            self.add_page(w, fields=[], signals={})
            w.site.pages['ready-code'] = ready_page
            reads = 0

            def navigate(params):
                nonlocal reads
                reads += 1
                if reads == 2:
                    w.site.go(w.site.tabs['T1'], 'ready-code')

            w.site.hooks['page.login_fields'] = navigate
            result = await w.login(w.session(), tab='T1', task_label='reauthorize')
            self.assertEqual((result['outcome'], result['signal']), ('invalidated', 'navigated'))
            self.assertEqual(w.relay.asked(), [])
            self.assertEqual(w.vault.calls, [])
        self.world(body, tabs={'T1': 'blank'})

    def test_main_frame_read_failure_records_only_counts_and_readiness_for_the_login_id(self):
        async def body(w):
            self.add_page(w, fields=[], signals={'observation_incomplete': True})
            result = await w.login(w.session(), tab='T1', task_label='reauthorize')
            [row] = [r for r in w.ctl.journal.tail() if r.get('op') == 'login.observe']
            self.assertEqual(row['request_id'], result['login_id'])
            self.assertRegex(row['detail'], r'^reads=[0-9]+ fields=0 codes=0 ready=True incomplete=True$')
        self.world(body, tabs={'T1': 'blank'})

    def test_the_reply_is_discarded_when_the_tab_moves_to_another_origin(self):
        async def body(w):
            self.add_page(w)
            task = w.start_login(w.session(), tab='T1', task_label='reauthorize')
            [wait] = await w.pending('code')
            w.site.go(w.site.tabs['T1'], 'elsewhere')
            reply = await w.deliver('code', value=CODE, wait=wait)
            self.assertEqual(reply['code'], 'navigated')
            self.assertEqual((await task)['outcome'], 'invalidated')
            self.assertEqual(w.site.fills, [])
            self.assertEqual(w.site.submits, [])
            w.nowhere(self, CODE)
        self.world(body, tabs={'T1': 'blank'})

    def test_the_telegram_cancel_button_declines_without_a_code_or_update_id(self):
        async def body(w):
            self.add_page(w)
            task = w.start_login(w.session(), tab='T1', task_label='reauthorize')
            [wait] = await w.pending('code')
            answer = {'v': 1, 'op': 'auth.deliver', 'request_id': wait.request_id, 'kind': 'code',
                      'value': None, 'decision': 'decline', 'update_id': None}
            self.assertEqual(await w.ctl.auth.deliver(answer), {'ok': True})
            result = await task
            self.assertEqual((result['outcome'], result['signal']), ('declined', 'code_cancelled'))
            self.assertEqual(w.site.fills, [])
        self.world(body, tabs={'T1': 'blank'})

    def test_an_uncertain_fill_clears_the_original_field_without_resubmitting(self):
        async def body(w):
            for error, signal in (
                (EngineError(-32002, 'fill_failed', {'reason': 'fill_failed'}), 'fill_failed'),
                (TimeoutError(), 'fill_lost'),
            ):
                with self.subTest(signal=signal):
                    tab = w.site.tabs['T1'] = Tab('T1', 'blank')
                    self.add_page(w)

                    def lose_response(params):
                        tab.values[(params['frame_id'], params['backend_node_id'])] = params['value']
                        raise error

                    w.site.hooks['page.fill_secret'] = lose_response
                    task = w.start_login(w.session(), tab='T1', task_label='reauthorize')
                    [wait] = await w.pending('code')
                    self.assertEqual(await w.deliver('code', value=CODE, wait=wait), {'ok': True})
                    result = await task
                    self.assertEqual((result['outcome'], result['signal']), ('unknown', signal))
                    self.assertEqual(tab.values, {})
                    self.assertEqual(tab.cleared, [901])
                    self.assertEqual(w.site.submits, [])
                    w.nowhere(self, CODE)
        self.world(body, tabs={'T1': 'blank'})

    def test_disconnecting_during_a_code_fill_clears_the_original_field(self):
        async def body(w):
            self.add_page(w)
            tab = w.site.tabs['T1']
            sent = asyncio.Event()

            async def fill_without_reply(params):
                tab.values[(params['frame_id'], params['backend_node_id'])] = params['value']
                sent.set()
                await asyncio.Future()

            w.site.hooks['page.fill_secret'] = fill_without_reply
            session = w.session()
            task = w.start_login(session, tab='T1', task_label='reauthorize')
            [wait] = await w.pending('code')
            self.assertEqual(await w.deliver('code', value=CODE, wait=wait), {'ok': True})
            await asyncio.wait_for(sent.wait(), 2)
            w.ctl.session_closed(session)
            result = await task
            self.assertEqual((result['outcome'], result['signal']), ('cancelled', 'requester_gone'))
            self.assertEqual(tab.values, {})
            self.assertEqual(tab.cleared, [901])
            self.assertEqual(w.site.calls.count('page.fill_secret'), 1)
            self.assertEqual(w.site.submits, [])
            w.nowhere(self, CODE)
        self.world(body, tabs={'T1': 'blank'})

    def test_delivery_checks_the_origin_even_if_the_loader_id_has_not_changed(self):
        async def body(w):
            self.add_page(w)
            task = w.start_login(w.session(), tab='T1', task_label='reauthorize')
            [wait] = await w.pending('code')
            w.site.tabs['T1'].page = 'elsewhere'
            self.assertEqual((await w.deliver('code', value=CODE, wait=wait))['code'], 'navigated')
            self.assertEqual((await task)['outcome'], 'invalidated')
            self.assertEqual(w.site.fills, [])
            w.nowhere(self, CODE)
        self.world(body, tabs={'T1': 'blank'})

    def test_a_changed_code_field_is_rejected_even_with_the_same_origin_and_loader(self):
        async def body(w):
            self.add_page(w)
            task = w.start_login(w.session(), tab='T1', task_label='reauthorize')
            [wait] = await w.pending('code')
            self.add_page(w, fields=[field(902, 'code')], signals={'code_only': 902})
            self.assertEqual(await w.deliver('code', value=CODE, wait=wait), {'ok': True})
            self.assertEqual((await task)['outcome'], 'invalidated')
            self.assertEqual(w.site.fills, [])
            w.nowhere(self, CODE)
        self.world(body, tabs={'T1': 'blank'})

    def test_an_origin_only_account_can_supply_enrolled_automatic_totp(self):
        async def body(w):
            self.add_page(w)
            account = w.vault.add('/web/code/demo/', [self.ORIGIN], password=None, auth='other',
                                  totp_auto=True, totp=True)
            w.vault.totp_codes = [CODE]
            result = await w.login(w.session(), tab='T1', task_label='reauthorize')
            self.assertEqual((result['outcome'], result.get('totp')), ('success', 'used'))
            self.assertEqual(result['account']['id'], account['id'])
            self.assertEqual(w.relay.asked(), [])
            self.assertEqual([r['operation'] for r in w.vault.calls if r['operation'] != 'pm.accounts'], ['pm.totp'])
            w.nowhere(self, CODE)
        self.world(body, tabs={'T1': 'blank'})

    def test_an_unproven_step_or_other_fields_do_not_trigger_a_code_prompt(self):
        async def body(w):
            for fields, signals in (
                ([field(901, 'code')], {}),
                ([field(901, 'code'), field(902, 'code')], {'code_only': 901}),
                ([field(901, 'code'), field(902, 'password')], {'code_only': 901}),
                ([field(901, 'code'), field(902, 'password', visible=False)], {'code_only': 901}),
                ([field(901, 'code', frame='FRAME')], {'code_only': 901}),
            ):
                with self.subTest(fields=fields, signals=signals):
                    self.add_page(w, fields=fields, signals=signals)
                    self.assertEqual((await w.login(w.session(), tab='T1', task_label='reauthorize'))['outcome'], 'refused')
            self.assertEqual(w.relay.asked(), [])
            self.assertEqual(w.site.fills, [])
        self.world(body, tabs={'T1': 'blank'})


class StepUpDialogTests(Case):
    """#1250: a site's 2FA dialog over a page with other fields is a code step, whatever the account's password state."""
    ORIGIN = 'https://vercel.example.test'
    #: The device page behind the dialog: its own code box and a field of another kind.
    BEHIND = (field(911, 'code'), field(912, 'username'))

    def add_page(self, w, *behind, dialog=True, after='granted', **extra):
        code = field(910, 'code', form=1, max_length=16, dialog=dialog, dialog_code=dialog)
        w.site.pages = {**w.site.pages,
                        'step-up': {'origin': self.ORIGIN, 'fields': [*behind, code], 'submit': after, **extra},
                        # The same document once the site took the code: the dialog is gone, the page behind it is not.
                        'closed': {'origin': self.ORIGIN, 'spa': True, 'fields': list(behind)},
                        'granted': {'origin': self.ORIGIN, 'fields': [], 'signals': {'signed_in': True}}}
        w.site.tabs['T1'].page = 'step-up'

    def notices(self, w):
        return [r for r in w.relay.requests if r['op'] == 'code.notice']

    async def answered(self, w, **args):
        task = w.start_login(w.session(), tab='T1', task_label='log in the CLI', **args)
        await w.until(lambda: task.done() or any(x.state == 'pending' for x in w.ctl.auth.waits.values()))
        self.assertFalse(task.done(), task.done() and task.result())
        await w.deliver('code', value=CODE)
        return await task

    def test_an_account_without_a_password_gets_the_prompt_and_only_the_dialog_is_filled(self):
        for auth in ('password', 'sso', 'passkey'):
            for dialog, behind in ((True, self.BEHIND), (True, (*self.BEHIND, field(913, 'password'))),
                                   (False, (field(912, 'username'),))):
                with self.subTest(auth=auth, dialog=dialog, behind=len(behind)):
                    async def body(w):
                        self.add_page(w, *behind, dialog=dialog)
                        account = w.vault.add('/web/vercel/demo/', [self.ORIGIN], password=None, auth=auth, label='Vercel')
                        result = await self.answered(w)
                        self.assertEqual((result['outcome'], result['account']['id']), ('success', account['id']))
                        self.assertEqual([f[2:] for f in w.site.fills], [(910, 'code', CODE)])
                        self.assertEqual(w.relay.asked('code')[0]['account_label'], 'Vercel')
                        self.assertEqual(self.notices(w), [])
                        w.nowhere(self, CODE)
                    self.world(body, tabs={'T1': 'blank'})

    def test_a_saved_password_is_never_put_in_the_page_behind_the_dialog(self):
        async def body(w):
            self.add_page(w, *self.BEHIND, field(913, 'password'), after='closed')
            w.vault.add('/web/vercel/demo/', [self.ORIGIN], label='Vercel')
            result = await self.answered(w)
            self.assertEqual((result['outcome'], result['signal']), ('success', 'left_login'))
            self.assertEqual([f[2:] for f in w.site.fills], [(910, 'code', CODE)])
            self.assertEqual(len(w.site.submits), 1)
        self.world(body, tabs={'T1': 'blank'})

    def test_a_login_form_inside_a_dialog_still_takes_its_password_first(self):
        async def body(w):
            self.add_page(w, field(914, 'username', form=1, dialog=True), field(915, 'password', form=1, dialog=True))
            w.vault.add('/web/vercel/demo/', [self.ORIGIN], label='Vercel')
            result = await w.login(w.session(), tab='T1', task_label='log in')
            self.assertEqual(result['outcome'], 'success')
            self.assertEqual([f[3] for f in w.site.fills], ['username', 'password'])
        self.world(body, tabs={'T1': 'blank'})

    def test_a_password_dialog_never_sends_the_password_to_the_page_behind_it(self):
        for attributes in ({}, {'autocomplete': 'new-password'}):
            with self.subTest(attributes=attributes):
                async def body(w):
                    self.add_page(w)
                    # Neither field is in a form: the page's own (an SMTP password) and the dialog's.
                    w.site.pages['step-up']['fields'] = [
                        field(930, 'password', form=-1), field(931, 'password', form=-1, dialog=True, attributes=attributes)]
                    w.vault.add('/web/vercel/demo/', [self.ORIGIN], label='Vercel')
                    result = await w.login(w.session(), tab='T1', task_label='log in')
                    self.assertEqual((result['outcome'], w.site.fills, w.site.submits), ('no_login_form', [], []))
                self.world(body, tabs={'T1': 'blank'})

    def test_password_fields_behind_a_code_dialog_do_not_stop_the_code(self):
        # A change-password page and a login form that sends its fields in the address: neither is ever filled.
        for behind in ((field(930, 'password', form=-1), field(931, 'password', form=-1)),
                       (field(930, 'password', form=-1, form_method='get'),)):
            with self.subTest(behind=len(behind)):
                async def body(w):
                    self.add_page(w)
                    w.site.pages['step-up']['fields'] = [*behind, field(910, 'code', form=-1, dialog=True, dialog_code=True)]
                    w.vault.add('/web/vercel/demo/', [self.ORIGIN], password=None, label='Vercel')
                    result = await self.answered(w)
                    self.assertEqual(result['outcome'], 'success')
                    self.assertEqual([f[2:] for f in w.site.fills], [(910, 'code', CODE)])
                self.world(body, tabs={'T1': 'blank'})

    def test_a_dialog_that_asks_for_no_sign_in_code_leaves_the_login_form_first(self):
        async def body(w):
            self.add_page(w)
            w.site.pages['step-up']['fields'] = [field(940, 'username'), field(941, 'password'),
                                                 field(942, 'code', form=1, dialog=True, attributes={'name': 'zip'})]
            w.vault.add('/web/vercel/demo/', [self.ORIGIN], label='Vercel')
            result = await w.login(w.session(), tab='T1', task_label='log in')
            self.assertEqual((result['outcome'], [f[2:4] for f in w.site.fills]),
                             ('success', [(940, 'username'), (941, 'password')]))
            self.assertEqual(w.relay.requests, [])
        self.world(body, tabs={'T1': 'blank'})

    def test_a_code_in_another_sites_frame_does_not_make_the_page_a_code_step(self):
        async def body(w):
            self.add_page(w)
            w.site.pages['step-up']['fields'] = [field(940, 'username'), field(942, 'code', frame='F1', origin=EVIL)]
            w.vault.add('/web/vercel/demo/', [self.ORIGIN], password=None, auth='sso', label='Vercel')
            result = await w.login(w.session(), tab='T1', task_label='log in')
            self.assertEqual((result['outcome'], result['signal'], w.site.fills), ('refused', 'no_provider', []))
        self.world(body, tabs={'T1': 'blank'})

    def test_every_box_of_a_code_dialog_is_filled_when_only_the_first_says_one_time_code(self):
        async def body(w):
            self.add_page(w)
            # Boxes of the page behind, outside any form as well, are not the dialog's.
            w.site.pages['step-up']['fields'] = [field(950, 'code', form=-1, max_length=1), *(
                field(951 + i, 'code', form=-1, max_length=1, dialog=True, **({'dialog_code': True} if i == 0 else {}))
                for i in range(len(CODE)))]
            w.vault.add('/web/vercel/demo/', [self.ORIGIN], label='Vercel')
            result = await self.answered(w)
            self.assertEqual((result['outcome'], [(f[2], f[4]) for f in w.site.fills]),
                             ('success', [(951 + i, c) for i, c in enumerate(CODE)]))
        self.world(body, tabs={'T1': 'blank'})

    def test_an_automatic_code_that_does_not_fit_or_whose_fill_is_unclear_is_told(self):
        for outcome, signal in (('invalid_code', 'code_length'), ('unknown', 'fill_failed'), ('unknown', 'fill_lost')):
            with self.subTest(signal=signal):
                async def body(w):
                    self.add_page(w, *self.BEHIND)
                    if signal == 'code_length':
                        w.site.pages['step-up']['fields'][-1]['max_length'] = 4
                    else:
                        call = w.ctl.engine.call

                        async def broken(op, params=None, **kw):
                            if op == 'page.fill_secret':
                                raise EngineError(-32002, 'fill_failed', {'reason': 'fill_failed'}) if signal == 'fill_failed' else TimeoutError()
                            return await call(op, params, **kw)
                        w.ctl.engine.call = broken
                    w.vault.add('/web/vercel/demo/', [self.ORIGIN], password=None, totp_auto=True, totp=True, label='Vercel')
                    w.vault.totp_codes = [CODE]
                    result = await w.login(w.session(), tab='T1', task_label='log in the CLI')
                    self.assertEqual((result['outcome'], result['signal']), (outcome, signal))
                    await w.until(lambda: self.notices(w))
                    self.assertEqual([n['reason_label'] for n in self.notices(w)],
                                     ['OS made the code itself, but could not enter it (' + signal + ').'])
                    w.nowhere(self, CODE)
                self.world(body, tabs={'T1': 'blank'})

    def test_an_automatic_code_that_could_not_be_entered_is_told(self):
        for signal in ('submit_background_tab', 'fill_not_filled'):
            with self.subTest(signal=signal):
                async def body(w):
                    self.add_page(w, *self.BEHIND)
                    if signal == 'fill_not_filled':
                        w.site.pages['step-up']['fields'][-1]['truncate'] = 3
                    else:
                        w.site.pages['step-up']['no_control'] = True
                        w.site.tabs['T1'].background = True
                    w.vault.add('/web/vercel/demo/', [self.ORIGIN], password=None, totp_auto=True, totp=True, label='Vercel')
                    w.vault.totp_codes = [CODE]
                    result = await w.login(w.session(), tab='T1', task_label='log in the CLI')
                    self.assertEqual((result['outcome'], result['signal']), ('refused', signal))
                    await w.until(lambda: self.notices(w))
                    self.assertEqual([n['reason_label'] for n in self.notices(w)],
                                     ['OS made the code itself, but could not enter it (' + signal + ').'])
                    w.nowhere(self, CODE)
                self.world(body, tabs={'T1': 'blank'})

    def test_the_notice_names_the_provider_page_that_asks_for_the_code(self):
        async def body(w):
            self.add_page(w)
            w.site.pages['step-up'].update(fields=[field(940, 'username')], submit='provider')
            w.site.pages['provider'] = {'origin': 'https://idp.example.test', 'fields': [*self.BEHIND]}
            idp = w.vault.add('/web/provider/demo/', ['https://idp.example.test'], label='Provider')
            w.vault.add('/web/vercel/demo/', [self.ORIGIN], password=None, auth='sso', idp=idp['id'], label='Vercel')
            w.relay.refuse = 'rate_limited'
            result = await w.login(w.session(), tab='T1', task_label='log in')
            self.assertEqual(result['signal'], 'relay_rate_limited')
            await w.until(lambda: self.notices(w))
            self.assertEqual([(n['origin'], n['service_label']) for n in self.notices(w)],
                             [('https://idp.example.test', 'Provider')])
        self.world(body, tabs={'T1': 'blank'})

    def test_automatic_totp_answers_the_dialog_without_a_prompt(self):
        async def body(w):
            self.add_page(w, *self.BEHIND)
            w.vault.add('/web/vercel/demo/', [self.ORIGIN], password=None, totp_auto=True, totp=True)
            w.vault.totp_codes = [CODE]
            result = await w.login(w.session(), tab='T1', task_label='log in the CLI')
            self.assertEqual((result['outcome'], result.get('totp')), ('success', 'used'))
            self.assertEqual(w.relay.requests, [])
        self.world(body, tabs={'T1': 'blank'})

    def test_a_password_page_after_the_code_is_still_refused_without_a_saved_password(self):
        async def body(w):
            self.add_page(w, *self.BEHIND, after='needs-password')
            w.site.pages['needs-password'] = {'origin': self.ORIGIN, 'fields': [field(920, 'password')]}
            w.vault.add('/web/vercel/demo/', [self.ORIGIN], password=None)
            result = await self.answered(w)
            self.assertEqual((result['outcome'], result['signal']), ('refused', 'no_password'))
            self.assertEqual([f[3] for f in w.site.fills], ['code'])
        self.world(body, tabs={'T1': 'blank'})

    def test_a_refused_code_step_tells_j3w1_why_no_prompt_came(self):
        async def body(w):
            self.add_page(w, *self.BEHIND)
            result = await w.login(w.session(), tab='T1', task_label='log in the CLI')
            self.assertEqual((result['outcome'], result['signal']), ('refused', 'no_account'))
            await w.until(lambda: self.notices(w))
            self.assertEqual(self.notices(w), [{
                'v': 1, 'op': 'code.notice', 'request_id': result['login_id'], 'task_label': 'log in the CLI',
                'service_label': 'this page', 'origin': self.ORIGIN,
                'reason_label': 'No saved account lists this site.'}])
            self.assertEqual(w.relay.asked(), [])
            # A prompt the relay did not take is said as well; a refusal on a page that asks for no code is not.
            w.vault.add('/web/vercel/demo/', [self.ORIGIN], password=None, label='Vercel')
            w.relay.refuse = 'rate_limited'
            result = await w.login(w.session(), tab='T1', task_label='log in the CLI')
            self.assertEqual((result['outcome'], result['signal']), ('challenge', 'relay_rate_limited'))
            await w.until(lambda: len(self.notices(w)) == 2)
            self.assertEqual(self.notices(w)[1]['service_label'], 'Vercel')
            w.site.pages['step-up']['fields'] = [field(921, 'password')]
            result = await w.login(w.session(), tab='T1', task_label='log in the CLI')
            self.assertEqual(result['signal'], 'no_password')
            await asyncio.gather(*w.ctl._tasks - {t for t in w.ctl._tasks if not t.done()})
            self.assertEqual(len(self.notices(w)), 2)
        self.world(body, tabs={'T1': 'blank'})

    def test_a_relay_that_is_down_never_changes_the_logins_outcome(self):
        async def body(w):
            self.add_page(w, *self.BEHIND)
            w.relay.down = True
            result = await w.login(w.session(), tab='T1', task_label='log in the CLI')
            self.assertEqual((result['outcome'], result['signal']), ('refused', 'no_account'))
        self.world(body, tabs={'T1': 'blank'})


class PasswordDialogTests(Case):
    """#1312: a dialog that asks for a password is the only place the saved password may go."""
    ORIGIN = 'https://mail.example.test'
    #: The page's own form: a mail server's user name and password.
    BEHIND = (field(970, 'username'), field(971, 'password'))

    def sign_in(self, fields, check):
        async def body(w):
            w.site.pages = {**w.site.pages, 'page': {'origin': self.ORIGIN, 'fields': list(fields), 'submit': 'granted'},
                            'granted': {'origin': self.ORIGIN, 'fields': [], 'signals': {'signed_in': True}}}
            w.site.tabs['T1'].page = 'page'
            w.vault.add('/web/mail/demo/', [self.ORIGIN], label='Mail')
            check(await w.login(w.session(), tab='T1', task_label='log in'), [f[2] for f in w.site.fills],
                  [s[2] for s in w.site.submits])
        self.world(body, tabs={'T1': 'blank'})

    @staticmethod
    def held(node, kind, form=1, index=0, **extra):
        return field(node, kind, **{'form': form, 'dialog': True, 'dialog_index': index, **extra})

    @staticmethod
    def refused(test):
        def check(result, fills, submits):
            test.assertEqual((result['outcome'], result['signal'], fills, submits), ('refused', 'ambiguous_dialog', [], []))
            test.assertIn('nothing was filled', result['message'])
        return check

    def test_a_password_dialog_beside_another_login_box_fills_nothing(self):
        name, sheet = self.held(979, 'username'), {'autocomplete': 'new-password'}
        held = self.held(980, 'password')
        for case, fields in {
                'sudo': (*self.BEHIND, held), 'login dialog': (*self.BEHIND, name, held), 'dialog first': (held, *self.BEHIND),
                'new password': (*self.BEHIND, self.held(980, 'password', attributes=sheet)),
                'change password': (*self.BEHIND, held, self.held(981, 'password')),
                'disabled in the dialog': (*self.BEHIND, self.held(980, 'password', enabled=False)),
                'disabled on the page': (field(971, 'password', enabled=False), held),
                'sign-up on the page': (field(971, 'password', attributes=sheet), held),
                'username step on the page': (field(970, 'username', attributes={'name': 'email'}),
                                              self.held(980, 'password', attributes=sheet)),
                'username said by autocomplete': (field(970, 'username', attributes={'autocomplete': 'username'}), held),
                'username said by name': (field(970, 'username', attributes={'name': 'login_id'}), held),
                'two dialogs': (held, self.held(981, 'password', form=2, index=1)),
                'the same number in another frame': (held, self.held(981, 'password', frame='F1')),
                'fields outside any form': (field(970, 'username', form=-1, attributes={'name': 'email'}),
                                            self.held(980, 'password', form=-1))}.items():
            with self.subTest(case):
                self.sign_in(fields, self.refused(self))

    def after(self, start, after, check):
        """A login whose first submit leads to a second page."""
        async def body(w):
            w.site.pages = {**w.site.pages, 'page': {'origin': self.ORIGIN, 'fields': list(start), 'submit': 'after'},
                            'after': {'origin': self.ORIGIN, 'submit': 'home', 'fields': list(after)}}
            w.site.tabs['T1'].page = 'page'
            w.vault.add('/web/mail/demo/', [self.ORIGIN], label='Mail')
            w.relay.refuse = 'rate_limited'
            check(await w.login(w.session(), tab='T1', task_label='log in'), [f[2] for f in w.site.fills])
        self.world(body, tabs={'T1': 'blank'})

    def test_after_a_submit_the_password_step_stops_and_the_code_step_goes_on(self):
        sheet = self.held(980, 'password', form=2, attributes={'autocomplete': 'new-password'})

        def stopped(result, fills):
            self.assertEqual((result['outcome'], result['signal'], fills), ('unknown', 'ambiguous_dialog', [970]))
        self.after([field(970, 'username')], [field(971, 'password'), sheet], stopped)

        def code(result, fills):
            self.assertEqual((result['signal'], fills), ('relay_rate_limited', [970, 971]))
        self.after(self.BEHIND, [field(990, 'code'), sheet], code)

    def test_a_dialog_without_a_password_field_does_not_stop_the_login_behind_it(self):
        # A cookie banner's search box and a newsletter popup's email box.
        for extra in (self.held(980, 'username', attributes={'name': 'newsletter'}),
                      self.held(980, 'code', attributes={'name': 'zip'})):
            with self.subTest(kind=extra['kind']):
                def check(result, fills, submits):
                    self.assertEqual((result['outcome'], fills, submits), ('success', [970, 971], [971]))
                self.sign_in((*self.BEHIND, extra), check)

    def test_a_dialog_that_is_the_pages_only_password_form_is_used_as_before(self):
        def check(result, fills, submits):
            self.assertEqual((result['outcome'], fills, submits), ('success', [979, 980], [980]))
        self.sign_in((self.held(979, 'username'), self.held(980, 'password')), check)

    def test_one_dialog_with_a_sign_in_and_a_sign_up_form_still_signs_in(self):
        def check(result, fills, submits):
            self.assertEqual((result['outcome'], fills, submits), ('success', [979, 980], [980]))
        self.sign_in((self.held(979, 'username'), self.held(980, 'password'), self.held(981, 'username', form=2),
                      self.held(982, 'password', form=2, attributes={'autocomplete': 'new-password'})), check)

    def test_a_dialog_in_another_sites_frame_does_not_stop_the_login(self):
        def check(result, fills, submits):
            self.assertEqual((result['outcome'], fills, submits), ('success', [970, 971], [971]))
        self.sign_in((*self.BEHIND, self.held(980, 'password', frame='F1', origin=EVIL)), check)


class WaitTests(Case):
    def test_a_code_is_asked_on_its_document_filled_exactly_and_used_once(self):
        async def body(w):
            orca = w.session('orca_agent')
            task = w.start_login(orca, account=w.acct['id'], tab='T1', task_label='deploy')
            [wait] = await w.pending('code')
            self.assertEqual([r['kind'] for r in w.relay.asked()], ['code'], 'the code is the only question')
            self.assertEqual((wait.target_id, wait.loader_id), ('T1', 'L-T1-2'), 'the code page')
            self.assertEqual(w.relay.asked('code')[-1]['account_label'], 'Demo')
            self.assertIsNone(w.ctl.control.flow, 'nothing holds the browser while the owner is asked')
            self.assertEqual(await w.deliver('code', value=CODE), {'ok': True})
            again = await w.ctl.auth.deliver({'v': 1, 'op': 'auth.deliver', 'request_id': wait.request_id, 'kind': 'code',
                                              'value': CODE, 'decision': None, 'update_id': 4243})
            self.assertEqual(again['code'], 'not_pending', 'a duplicate is refused')
            r = await task
            self.assertEqual(r['outcome'], 'success')
            self.assertEqual(w.filled()[-1], ('code', CODE), 'exactly the delivered characters, leading zero included')
            self.assertIsNone(wait.future, 'the wait keeps no value once used')
            w.nowhere(self, PASSWORD, CODE)
        self.world(body, tabs={'T1': 'login-2fa'})

    def test_split_boxes_get_one_character_each_and_a_code_that_does_not_fit_is_not_filled(self):
        async def body(w):
            owner = w.session('owner')
            task = w.start_login(owner, account=w.acct['id'], tab='T1', task_label='t')
            await w.pending('code')
            await w.deliver('code', value=CODE)
            r = await task
            self.assertEqual(r['outcome'], 'success')
            self.assertEqual([f[1] for f in w.filled()], list(CODE))
            w.site.tabs['T2'] = Tab('T2', 'code')
            task = w.start_login(owner, account=w.acct['id'], tab='T2', task_label='t')
            await w.pending('code')
            await w.deliver('code', value=CODE + '9')
            r = await task
            self.assertEqual((r['outcome'], r['signal']), ('invalid_code', 'code_length'))
            self.assertEqual(w.filled('T2'), [])
            w.site.tabs['T3'] = Tab('T3', 'code')
            task = w.start_login(owner, account=w.acct['id'], tab='T3', task_label='t')
            await w.pending('code')
            await w.deliver('code', value='04\n73')
            self.assertEqual((await task)['signal'], 'code_characters')
        self.world(body, tabs={'T1': 'boxes'})

    def test_cancel_expiry_rejection_and_one_fresh_request_after_an_unclear_outcome(self):
        async def body(w):
            owner = w.session('owner')
            task = w.start_login(owner, account=w.acct['id'], tab='T1', task_label='t')
            await w.pending('code')
            await w.deliver('code', decision='decline')                 # the owner's Cancel
            self.assertEqual(((r := await task)['outcome'], r['signal']), ('declined', 'code_cancelled'))
            w.site.tabs['T1'] = Tab('T1', 'code')
            task = w.start_login(owner, account=w.acct['id'], tab='T1', task_label='t')
            [wait] = await w.pending('code')
            wait.expires = time.time() - 1
            w.ctl.auth.expire()
            self.assertEqual(((r := await task)['outcome'], r['signal']), ('expired', 'code_expired'))
            w.site.tabs['T1'] = Tab('T1', 'code')
            task = w.start_login(owner, account=w.acct['id'], tab='T1', task_label='t')
            await w.pending('code')
            await w.deliver('code', value='1234567')                    # wrong: the code page comes back
            self.assertEqual(((r := await task)['outcome'], r['signal']), ('failure', 'code_rejected'))
            # Nothing visible after a code: look again; the challenge is still there, so one fresh request, then stop.
            task = w.start_login(owner, account=w.acct['id'], tab='T2', task_label='t')
            for _ in range(2):
                await w.pending('code')
                await w.deliver('code', value=CODE)
            r = await task
            self.assertEqual((r['outcome'], r['signal']), ('challenge', 'code_attempts_used'))
            self.assertEqual(len([x for x in w.relay.asked('code') if True]), 5)
            self.assertEqual([x['step'] for x in r['steps']].count('recheck'), 2)
            w.nowhere(self, CODE)
        self.world(body, tabs={'T1': 'code', 'T2': 'login-stuck-code'})

    def test_two_outstanding_code_waits_never_take_each_others_codes(self):
        async def body(w):
            one, two = w.session('orca_agent'), w.session('coding_worker')
            t1 = w.start_login(one, account=w.acct['id'], tab='T1', task_label='first')
            t2 = w.start_login(two, account=w.acct['id'], tab='T2', task_label='second')
            waits = await w.pending('code', 2)
            by_tab = {wt.target_id: wt for wt in waits}
            self.assertEqual(set(by_tab), {'T1', 'T2'})
            other = '7654321'
            await w.deliver('code', value=other, wait=by_tab['T2'])      # the second answered first
            await w.deliver('code', value=CODE, wait=by_tab['T1'])
            r1, r2 = await t1, await t2
            self.assertEqual(w.filled('T1')[-1], ('code', CODE))
            self.assertEqual(w.filled('T2')[-1], ('code', other))
            self.assertEqual(r1['outcome'], 'success')
            self.assertEqual((r2['outcome'], r2['signal']), ('failure', 'code_rejected'), 'T2 got its own (wrong) code')
        self.world(body, tabs={'T1': 'login-2fa', 'T2': 'login-2fa'})

    def test_pm3_a_navigation_right_after_the_start_is_not_this_login(self):
        # PM-3: a login acts on the document it started on. Another document (here the same login page, loaded again on
        # the same allowed origin) that appears after the start and before the first fill is not this login's: nothing
        # is filled or submitted there. Only the login's own submit, or the owner's continuation of a human step, moves
        # it to a new document.
        async def body(w):
            looks = {'T1': 0, 'T2': 0}

            def navigate_at(n):
                def hook(params):
                    tab = params['target_id']
                    looks[tab] += 1
                    if looks[tab] == n[tab]:
                        w.site.go(w.site.tabs[tab], 'login')
                return hook
            # An Orca agent (T1) and the owner (T2) alike: 1 the start, 2 the first look after the account was read.
            w.site.hooks['page.login_fields'] = navigate_at({'T1': 2, 'T2': 2})
            r = await w.login(w.session('orca_agent'), account=w.acct['id'], tab='T1', task_label='t')
            self.assertEqual((r['outcome'], r['signal'], r['entry']), ('invalidated', 'navigated', None))
            r = await w.login(w.session('owner'), account=w.acct['id'], tab='T2', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('invalidated', 'navigated'))
            self.assertEqual((w.site.fills, w.site.submits), ([], []))
            self.assertFalse([c for c in w.vault.calls if c['operation'] == 'pm.fill'], 'the vault was not even asked')
            # The login's own submit moves it on: username first, then the password page it submitted to.
            del w.site.hooks['page.login_fields']
            w.site.tabs['T1'] = Tab('T1', 'user-step')
            r = await w.login(w.session('owner'), account=w.acct['id'], tab='T1', task_label='t')
            self.assertEqual(r['outcome'], 'success')
        self.world(body, tabs={'T1': 'login', 'T2': 'login'})

    def test_a_navigation_invalidates_a_pending_fill_unless_the_login_caused_it(self):
        async def body(w):
            owner = w.session('owner')
            task = w.start_login(owner, account=w.acct['id'], tab='T1', task_label='t')
            await w.pending('code')
            w.site.go(w.site.tabs['T1'], 'code')                          # something else reloaded the code page
            reply = await w.deliver('code', value=CODE)
            self.assertEqual(reply['code'], 'navigated')
            r = await task
            self.assertEqual((r['outcome'], r['signal']), ('invalidated', 'navigated'))
            self.assertNotIn(('code', CODE), w.filled())
            # The page changes between the look and the fill: the engine refuses, nothing is filled.
            w.site.tabs['T2'] = Tab('T2', 'login')

            def moved(params):
                w.site.hooks.pop('page.fill_secret')
                w.site.go(w.site.tabs['T2'], 'login')
            w.site.hooks['page.fill_secret'] = moved
            r = await w.login(owner, account=w.acct['id'], tab='T2', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('invalidated', 'navigated'))
            self.assertEqual(w.filled('T2'), [])
            # A redirect to an origin the account does not list: nothing is filled there.
            w.site.tabs['T3'] = Tab('T3', 'user-step')
            w.site.pages['user-step-evil'] = dict(PAGES['user-step'], submit='elsewhere')
            w.site.tabs['T3'].page = 'user-step-evil'
            r = await w.login(owner, account=w.acct['id'], tab='T3', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('invalidated', 'origin_left'))
            self.assertEqual(w.filled('T3'), [('username', USERNAME)])
        self.world(body, tabs={'T1': 'login-2fa'})

    def test_totp_answers_an_enrolled_account_and_an_unsynchronized_clock_asks_the_owner(self):
        async def body(w):
            owner = w.session('owner')
            w.vault.totp_codes = ['246810']
            r = await w.login(owner, account=w.totp['id'], tab='T1', task_label='t')
            self.assertEqual((r['outcome'], r['totp']), ('success', 'used'))
            self.assertEqual(w.relay.asked('code'), [], 'TOTP needs no question')
            [call] = [c for c in w.vault.calls if c['operation'] == 'pm.totp']
            self.assertEqual(call, {'operation': 'pm.totp', 'alias': DEV, 'account': '/web/totp/demo/', 'origin': T,
                                    'on_behalf': 'owner'})
            w.site.tabs['T1'] = Tab('T1', 'totp-login')
            w.vault.fail['pm.totp'] = 'clock_unsynchronized'
            task = w.start_login(owner, account=w.totp['id'], tab='T1', task_label='t')
            await w.pending('code')
            await w.deliver('code', value='246810')
            r = await task
            self.assertEqual((r['outcome'], r['totp']), ('success', 'clock_unsynchronized'))
            w.nowhere(self, '246810')
        self.world(body, tabs={'T1': 'totp-login'})

    def test_a_human_step_waits_for_done_cancel_or_the_owners_resume_and_survives_the_takeover(self):
        async def body(w):
            owner = w.session('owner')
            task = w.start_login(owner, account=w.acct['id'], tab='T1', task_label='t')
            [wait] = await w.pending('human')
            asked = w.relay.asked('human')[-1]
            self.assertEqual(asked['factor'], 'passkey')
            self.assertIsNone(w.ctl.control.flow)
            w.ctl.control.takeover('owner')                       # the owner takes over to do it: the wait stays
            self.assertEqual(wait.state, 'pending')
            w.site.go(w.site.tabs['T1'], 'home')                 # the owner finished it in the viewer
            self.assertEqual(await w.deliver('human', decision='approve'), {'ok': True}, 'Done, whatever the page did')
            r = await task
            self.assertEqual((r['outcome'], r['signal'], r['human_factor']), ('success', 'owner_finished', 'passkey'))
            w.ctl.control.resume('owner')
            # Cancel ends it as declined.
            w.site.tabs['T1'] = Tab('T1', 'login-passkey')
            task = w.start_login(owner, account=w.acct['id'], tab='T1', task_label='t')
            await w.pending('human')
            await w.deliver('human', decision='decline')
            self.assertEqual(((r := await task)['outcome'], r['signal']), ('declined', 'human_cancelled'))
            # The owner's resume in the viewer re-verifies too, and closes the Telegram prompt.
            w.site.tabs['T1'] = Tab('T1', 'login-passkey')
            task = w.start_login(owner, account=w.acct['id'], tab='T1', task_label='t')
            [wait] = await w.pending('human')
            w.ctl.control.takeover('owner')
            w.site.go(w.site.tabs['T1'], 'home')
            w.ctl.control.resume('owner')
            r = await task
            self.assertEqual((r['outcome'], r['signal']), ('success', 'owner_finished'))
            self.assertEqual(wait.state, 'cancelled')
            self.assertIn({'v': 1, 'op': 'auth.cancel', 'request_id': wait.request_id}, w.relay.requests)
            # A stop ends it.
            w.site.tabs['T1'] = Tab('T1', 'login-passkey')
            task = w.start_login(owner, account=w.acct['id'], tab='T1', task_label='t')
            await w.pending('human')
            w.ctl.control.stop_agents('owner')
            self.assertEqual((await task)['outcome'], 'cancelled')
            w.ctl.control.resume('owner')
        self.world(body, tabs={'T1': 'login-passkey'})

    def test_a_takeover_or_a_departed_requester_stops_the_login_and_clears_what_was_not_submitted(self):
        async def body(w):
            orca = w.session('orca_agent')
            task = w.start_login(orca, account=w.acct['id'], tab='T2', task_label='t')
            await w.pending('code')
            w.ctl.control.takeover('owner')
            self.assertEqual(((r := await task)['outcome'], r['signal']), ('cancelled', 'takeover'))
            w.ctl.control.resume('owner')
            w.site.tabs['T2'] = Tab('T2', 'login-2fa')
            task = w.start_login(orca, account=w.acct['id'], tab='T2', task_label='t')
            await w.pending('code')
            w.ctl.session_closed(orca)
            self.assertEqual((await task)['outcome'], 'cancelled')
            # The password fill fails after the username was filled: the username is cleared.
            owner = w.session('owner')
            original = w.site.handle

            async def failing(method, params):
                if method == 'page.fill_secret' and 'S3ntinel' in params['value']:
                    raise EngineError(-32001, 'hidden', {'refusal': 'hidden'})
                return await original(method, params)
            w.site.handle = failing
            r = await w.login(owner, account=w.acct['id'], tab='T1', task_label='t')
            self.assertEqual((r['outcome'], r['signal'], r['cleared_fields']), ('refused', 'fill_hidden', 1))
            self.assertEqual(w.site.tabs['T1'].cleared, [10])
        self.world(body, tabs={'T1': 'login', 'T2': 'login-2fa'})


# ======================================================================================================
# Refusals, the vault, the tool
# ======================================================================================================

class DeviceApprovalTests(Case):
    PROMPT = 'Check your Samsung phone\n15\nTap Yes, then tap 15 on your phone.'

    def world(self, body, **kwargs):
        async def checked(w):
            try:
                await body(w)
            finally:
                for item in w.ctl.logins.items.values():
                    if item.task is not None and not item.task.done():
                        item.task.cancel()
                await asyncio.gather(*(item.task for item in w.ctl.logins.items.values() if item.task),
                                     return_exceptions=True)
        super().world(checked, **kwargs)

    def device(self, w, number='15', prompt=None):
        challenge = {'prompt': prompt or self.PROMPT, 'number': number,
                     'device': 'Samsung phone', 'expiry': 'Expires in 2 minutes'}
        w.site.pages = {**w.site.pages, 'device': {'origin': A, 'fields': [],
                        'signals': {'device_approval': True, 'device_challenge': challenge}}}
        w.site.tabs['T1'] = Tab('T1', 'device')
        return challenge

    def test_the_page_number_and_exact_prompt_reach_the_existing_auth_card(self):
        async def body(w):
            for number, prompt in (('15', self.PROMPT), (None, 'Check your phone. Tap Yes to approve this sign-in.')):
                challenge = self.device(w, number, prompt)
                task = w.start_login(w.session(), account=w.acct['id'], tab='T1', task_label='the exact account change')
                await w.pending('human')
                self.assertEqual(w.relay.asked('human')[-1]['challenge'], challenge)
                self.assertEqual(w.relay.asked('human')[-1]['task_label'], 'the exact account change')
                self.assertEqual(w.relay.asked('human')[-1]['account_label'], USERNAME)
                self.assertIsNone(w.ctl.control.flow)
                await w.deliver('human', decision='decline')
                self.assertEqual((await task)['outcome'], 'declined')
        self.world(body)

    def test_a_changed_number_replaces_the_old_card_and_old_answers_are_refused(self):
        async def body(w):
            self.device(w)
            task = w.start_login(w.session(), account=w.acct['id'], tab='T1', task_label='t')
            [old] = await w.pending('human')
            w.site.pages['device']['signals']['device_challenge'] = {
                'prompt': self.PROMPT.replace('15', '42'), 'number': '42',
                'device': 'Samsung phone', 'expiry': 'Expires in 2 minutes'}
            # The replacement request and the separately scheduled cancellation can arrive in either order.
            cancelled = {'v': 1, 'op': 'auth.cancel', 'request_id': old.request_id}
            await w.until(lambda: len(w.relay.asked('human')) == 2 and cancelled in w.relay.requests)
            [fresh] = await w.pending('human')
            self.assertNotEqual(old.request_id, fresh.request_id)
            self.assertEqual(old.state, 'cancelled')
            self.assertEqual(w.relay.asked('human')[-1]['challenge']['number'], '42')
            self.assertEqual((await w.deliver('human', decision='approve', wait=old))['code'], 'not_pending')
            self.assertIn({'v': 1, 'op': 'auth.cancel', 'request_id': old.request_id}, w.relay.requests)
            w.site.go(w.site.tabs['T1'], 'home')
            await w.deliver('human', decision='approve', wait=fresh)
            self.assertEqual((await task)['outcome'], 'success')
        self.world(body)

    def test_a_replaced_device_card_is_cancelled_after_the_relay_recovers(self):
        async def body(w):
            challenge = self.device(w)
            task = w.start_login(w.session(), account=w.acct['id'], tab='T1', task_label='t')
            [old] = await w.pending('human')
            w.relay.down = True
            w.site.pages['device']['signals']['device_challenge'] = dict(
                challenge, prompt=self.PROMPT.replace('15', '42'), number='42')
            cancel = {'v': 1, 'op': 'auth.cancel', 'request_id': old.request_id}
            await w.until(lambda: cancel in w.relay.requests)
            self.assertEqual(old.state, 'cancelled')
            self.assertEqual((await w.deliver('human', decision='approve', wait=old))['code'], 'not_pending')
            await task

            attempts = w.relay.requests.count(cancel)
            w.relay.down = False
            await w.until(lambda: w.relay.requests.count(cancel) > attempts)
            self.assertEqual((await w.deliver('human', decision='approve', wait=old))['code'], 'not_pending')
        self.world(body)

    def test_expiry_with_a_fresh_page_number_replaces_once_then_stops(self):
        async def body(w):
            self.device(w)
            task = w.start_login(w.session(), account=w.acct['id'], tab='T1', task_label='t')
            [old] = await w.pending('human')
            old.expires = 0
            w.site.pages['device']['signals']['device_challenge'] = {
                'prompt': 'Check your phone. Tap 9 to approve this sign-in.', 'number': '9',
                'device': None, 'expiry': None}
            w.ctl.auth.expire()
            await w.until(lambda: len(w.relay.asked('human')) == 2)
            [fresh] = await w.pending('human')
            self.assertEqual(w.relay.asked('human')[-1]['challenge']['number'], '9')
            w.site.pages['device']['signals']['device_challenge']['number'] = '27'
            result = await task
            self.assertEqual((result['outcome'], result['signal']), ('human_required', 'device_approval'))
            self.assertEqual(fresh.state, 'cancelled')
            self.assertEqual(len(w.relay.asked('human')), 2)
        self.world(body)

    def test_ticking_expiry_is_not_a_new_challenge_but_an_answer_cannot_approve_a_new_number(self):
        async def body(w):
            challenge = self.device(w, prompt=self.PROMPT + '\nExpires in 2 minutes')
            task = w.start_login(w.session(), account=w.acct['id'], tab='T1', task_label='t')
            [old] = await w.pending('human')
            w.site.pages['device']['signals']['device_challenge'] = dict(challenge,
                prompt=self.PROMPT + '\nExpires in 1 minute', expiry='Expires in 1 minute')
            before = w.site.calls.count('page.login_fields')
            await w.until(lambda: w.site.calls.count('page.login_fields') > before)
            self.assertEqual(len(w.relay.asked('human')), 1)
            # The number changes after the tap but before the login consumes its answer.
            self.assertEqual(await w.deliver('human', decision='approve', wait=old), {'ok': True})
            w.site.pages['device']['signals']['device_challenge'] = dict(challenge,
                prompt=self.PROMPT.replace('15', '42'), number='42')
            await w.until(lambda: len(w.relay.asked('human')) == 2)
            self.assertFalse(task.done())
            await w.deliver('human', decision='decline')
            self.assertEqual((await task)['outcome'], 'declined')
        self.world(body)

    def test_failure_choices_are_preserved_for_the_agent_without_a_new_login(self):
        async def body(w):
            for choice in ('no_prompt', 'number_differs', 'another_way'):
                self.device(w)
                task = w.start_login(w.session(), account=w.acct['id'], tab='T1', task_label='t')
                await w.pending('human')
                self.assertEqual(await w.deliver('human', decision=choice), {'ok': True})
                result = await task
                self.assertEqual((result['outcome'], result['human_answer']), ('human_required', choice))
                self.assertEqual(result['device_challenge']['prompt'], self.PROMPT)
            self.assertEqual(w.site.fills + w.site.submits, [])
            self.assertEqual(len(w.relay.asked('human')), 3)
        self.world(body)

    def test_split_lone_and_multiple_expiry_countdowns_do_not_replace_the_card(self):
        async def body(w):
            layouts = (('Expires in\n{}\nseconds', 'Expires in'), ('0:{}', None),
                       ('2 attempts remaining\nExpires in {} seconds', None))
            for template, expiry in layouts:
                with self.subTest(template=template):
                    challenge = self.device(w, prompt=self.PROMPT + '\n' + template.format('30'))
                    challenge['expiry'] = expiry
                    task = w.start_login(w.session(), account=w.acct['id'], tab='T1', task_label='t')
                    [wait] = await w.pending('human')
                    count = len(w.relay.asked('human'))
                    for seconds in ('29', '28'):
                        w.site.pages['device']['signals']['device_challenge'] = dict(challenge,
                            prompt=self.PROMPT + '\n' + template.format(seconds))
                        before = w.site.calls.count('page.login_fields')
                        await w.until(lambda: w.site.calls.count('page.login_fields') > before + 1)
                        self.assertEqual(wait.state, 'pending')
                        self.assertEqual(len(w.relay.asked('human')), count)
                        self.assertFalse(task.done())
                    await w.deliver('human', decision='decline')
                    self.assertEqual((await task)['outcome'], 'declined')
        self.world(body)

    def test_abbreviated_countdowns_keep_the_original_wait_across_multiple_ticks(self):
        for template, expiry in (('{}s', None), ('{}sec', None), ('{}min', None), ('Expires in {}s', 'Expires in 30s')):
            with self.subTest(timer=template):
                async def body(w):
                    challenge = self.device(w, prompt=self.PROMPT + '\n' + template.format('30'))
                    challenge['expiry'] = expiry
                    task = w.start_login(w.session(), account=w.acct['id'], tab='T1', task_label='t')
                    [wait] = await w.pending('human')
                    count = len(w.relay.asked('human'))
                    for seconds in ('25', '20'):
                        w.site.pages['device']['signals']['device_challenge'] = dict(challenge,
                            prompt=self.PROMPT + '\n' + template.format(seconds),
                            expiry=template.format(seconds) if expiry else None)
                        before = w.site.calls.count('page.login_fields')
                        await w.until(lambda: w.site.calls.count('page.login_fields') > before + 1)
                        self.assertEqual(wait.state, 'pending')
                        self.assertEqual(len(w.relay.asked('human')), count)
                        self.assertFalse(task.done())
                    await w.deliver('human', decision='decline', wait=wait)
                    self.assertEqual((await task)['outcome'], 'declined')
                self.world(body)

    def test_compound_and_bare_expiry_ticks_keep_one_wait_as_units_drop_away(self):
        timers = (('Expires in 2 minutes', 'Expires in 1 minute 59 seconds', 'Expires in 59 seconds'),
                  ('1 min 5 s', '59 s', '30s'),
                  ('1 hour, 1 minute and 5 seconds', '1 minute and 4 seconds', '59 seconds'),
                  ('Expires (30)', 'Expires (25)', 'Expires (20)'),
                  ('Expires - 30', 'Expires - 25', 'Expires - 20'),
                  ('Expiring in 30', 'Expiring in 25', 'Expiring in 20'))
        for sequence in timers:
            with self.subTest(sequence=sequence):
                async def body(w):
                    challenge = self.device(w, prompt=self.PROMPT + '\n' + sequence[0])
                    challenge['expiry'] = sequence[0]
                    task = w.start_login(w.session(), account=w.acct['id'], tab='T1', task_label='t')
                    [wait] = await w.pending('human')
                    for timer in sequence[1:]:
                        w.site.pages['device']['signals']['device_challenge'] = dict(challenge,
                            prompt=self.PROMPT + '\n' + timer, expiry=timer)
                        before = w.site.calls.count('page.login_fields')
                        await w.until(lambda: w.site.calls.count('page.login_fields') > before + 1)
                        self.assertEqual(wait.state, 'pending')
                        self.assertEqual(len(w.relay.asked('human')), 1)
                        self.assertFalse(task.done())
                    await w.deliver('human', decision='decline', wait=wait)
                    self.assertEqual((await task)['outcome'], 'declined')
                self.world(body)

    def test_spanish_countdown_keeps_the_original_wait_when_its_units_change(self):
        async def body(w):
            challenge = self.device(w, prompt=self.PROMPT + '\nQuedan 2 minutos')
            task = w.start_login(w.session(), account=w.acct['id'], tab='T1', task_label='t')
            [wait] = await w.pending('human')
            for timer in ('1 minuto y 1 segundo', '59 segundos'):
                w.site.pages['device']['signals']['device_challenge'] = dict(
                    challenge, prompt=self.PROMPT + '\nQuedan ' + timer)
                before = w.site.calls.count('page.login_fields')
                await w.until(lambda: w.site.calls.count('page.login_fields') > before + 1)
                self.assertEqual(wait.state, 'pending')
                self.assertEqual(len(w.relay.asked('human')), 1)
            await w.deliver('human', decision='decline', wait=wait)
            self.assertEqual((await task)['outcome'], 'declined')
        self.world(body)

    def test_punctuated_compound_countdowns_keep_the_same_card_and_wait(self):
        timers = (('1 min. 5 s', '59 s', '30s'),
                  ('1 minute, and 59 seconds', '59 seconds', '30 seconds'),
                  ('2 minutes', '1 minute, and 59 seconds', '59 seconds'))
        for sequence in timers:
            with self.subTest(sequence=sequence):
                async def body(w):
                    challenge = self.device(w, prompt=self.PROMPT + '\n' + sequence[0])
                    challenge['expiry'] = sequence[0]
                    task = w.start_login(w.session(), account=w.acct['id'], tab='T1', task_label='t')
                    [wait] = await w.pending('human')
                    for timer in sequence[1:]:
                        w.site.pages['device']['signals']['device_challenge'] = dict(challenge,
                            prompt=self.PROMPT + '\n' + timer, expiry=timer)
                        before = w.site.calls.count('page.login_fields')
                        await w.until(lambda: w.site.calls.count('page.login_fields') > before + 1)
                        self.assertEqual(wait.state, 'pending')
                        self.assertEqual(len(w.relay.asked('human')), 1)
                        self.assertEqual([w.ctl.auth.waits[wait.request_id]], await w.pending('human'))
                        self.assertFalse(task.done())
                    await w.deliver('human', decision='decline', wait=wait)
                    self.assertEqual((await task)['outcome'], 'declined')
                self.world(body)

    def test_device_choices_and_challenges_are_not_accepted_on_other_steps(self):
        async def body(w):
            task = w.start_login(w.session(), account=w.acct['id'], tab='T1', task_label='t')
            await w.pending('human')
            for choice in ('no_prompt', 'number_differs', 'another_way'):
                self.assertEqual((await w.deliver('human', decision=choice))['code'], 'invalid')
            with self.assertRaises(login.AuthRefused):
                await w.ctl.auth.register(kind='human', factor='captcha', challenge={'prompt': self.PROMPT,
                    'number': '15', 'device': None, 'expiry': None}, account='demo', task_label='t',
                    service_label='Example', account_label='Demo', session=w.session(), target_id='T1')
            await w.deliver('human', decision='decline')
            await task
        self.world(body, tabs={'T1': 'login-passkey'})

    def test_changed_instructions_replace_once_even_with_an_unchanged_number(self):
        for number in ('15', None):
            with self.subTest(number=number):
                async def body(w):
                    prompt = 'Expires in 30s; tap Yes on your phone to sign in.'
                    challenge = self.device(w, number=number, prompt=prompt)
                    challenge['expiry'] = prompt  # The expiry quote itself can include instructions.
                    task = w.start_login(w.session(), account=w.acct['id'], tab='T1', task_label='t')
                    [old] = await w.pending('human')
                    fresh_prompt = 'Expires in 25s; open the authenticator to sign in.'
                    w.site.pages['device']['signals']['device_challenge'] = dict(challenge,
                        prompt=fresh_prompt, expiry=fresh_prompt)
                    await w.until(lambda: len(w.relay.asked('human')) == 2)
                    [fresh] = await w.pending('human')
                    self.assertEqual(old.state, 'cancelled')
                    self.assertEqual((await w.deliver('human', decision='approve', wait=old))['code'], 'not_pending')
                    self.assertEqual(fresh.challenge['number'], number)
                    self.assertEqual(fresh.challenge['prompt'], fresh_prompt)
                    w.site.pages['device']['signals']['device_challenge'] = dict(challenge,
                        prompt='Expires in 20s; use your other device to sign in.', expiry=None)
                    result = await task
                    self.assertEqual((result['outcome'], result['signal']), ('human_required', 'device_approval'))
                    self.assertEqual(fresh.state, 'cancelled')
                    self.assertEqual(len(w.relay.asked('human')), 2)
                    self.assertEqual(w.site.fills + w.site.submits, [])
                self.world(body)

    def test_one_transient_observer_read_error_keeps_the_same_wait(self):
        async def body(w):
            self.device(w)
            task = w.start_login(w.session(), account=w.acct['id'], tab='T1', task_label='t')
            [wait] = await w.pending('human')
            reads = []
            def look(params):
                reads.append(params)
                if len(reads) == 1:
                    raise EngineError(-32002, 'context changed', {'reason': 'cdp_error'})
            w.site.hooks['page.login_fields'] = look
            await w.until(lambda: len(reads) >= 3 or task.done())
            self.assertFalse(task.done())
            self.assertEqual(wait.state, 'pending')
            self.assertEqual(len(w.relay.asked('human')), 1)
            await w.deliver('human', decision='decline')
            self.assertEqual((await task)['outcome'], 'declined')
        self.world(body)

    def test_persistent_read_errors_or_a_gone_tab_end_the_wait_without_filling(self):
        for reason, expected_reads, outcome in (('cdp_error', 2, 'unknown'), ('target_gone', 1, 'invalidated'),
                                                ('not_connected', 1, 'unknown')):
            with self.subTest(reason=reason):
                async def body(w):
                    self.device(w)
                    task = w.start_login(w.session(), account=w.acct['id'], tab='T1', task_label='t')
                    [wait] = await w.pending('human')
                    reads = []
                    def look(params):
                        reads.append(params)
                        raise EngineError(-32002, reason, {'reason': reason})
                    w.site.hooks['page.login_fields'] = look
                    self.assertEqual((await task)['outcome'], outcome)
                    self.assertEqual(len(reads), expected_reads)
                    self.assertEqual(wait.state, 'cancelled')
                    self.assertEqual(len(w.relay.asked('human')), 1)
                    self.assertEqual(w.site.fills + w.site.submits, [])
                self.world(body)

class ToolTests(Case):
    def test_refusals_before_and_during_a_login(self):
        async def body(w):
            owner = w.session('owner')
            for args, code in (({'account': 'nope', 'tab': 'T1', 'task_label': 't'}, 'invalid'),
                               ({'account': w.acct['id'], 'tab': 'T1', 'task_label': 'a\nb'}, 'invalid'),
                               ({'account': w.acct['id'], 'tab': 'T1', 'task_label': 't', 'password': 'x'}, 'invalid'),
                               ({'account': w.acct['id'], 'tab': 'T1', 'task_label': 't', 'source': {'kind': 'telegram'}},
                                'invalid'),
                               ({'account': w.acct['id'], 'entry': 'e1', 'tab': 'T1', 'task_label': 't'}, 'invalid'),
                               ({'account': w.acct['id'], 'entry': 'E' + '0' * 16, 'tab': 'T1', 'task_label': 't'},
                                'invalid'),
                               ({'account': 42, 'tab': 'T1', 'task_label': 't'}, 'invalid')):
                with self.subTest(args=args), self.assertRaises(login.Refused) as caught:
                    await w.login(owner, **args)
                self.assertEqual(caught.exception.code, code)
            r = await w.login(owner, account='/web/nobody/demo/', tab='T1', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('refused', 'unknown_account'))
            self.assertIn({'id': w.acct['id'], 'label': 'Demo', 'service': 'Example', 'path': '/web/example/demo/'},
                          r['candidates'])
            r = await w.login(owner, account=w.passkey['id'], tab='T1', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('refused', 'no_password'))
            r = await w.login(owner, account=w.acct['id'], tab='T2', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('refused', 'origin_mismatch'))
            r = await w.login(owner, account=w.acct['id'], tab='GONE', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('invalidated', 'tab_gone'))
            self.assertEqual(w.filled() + w.filled('T2'), [])
            orca = w.session('orca_agent')
            first = w.start_login(orca, account=w.acct['id'], tab='T3', task_label='t')
            await w.pending('code')
            with self.assertRaises(login.Refused) as caught:
                await w.login(owner, account=w.acct['id'], tab='T3', task_label='t')
            self.assertEqual(caught.exception.code, 'login_in_progress')
            await w.deliver('code', decision='decline')
            await first
            w.ctl.control.takeover('owner')
            with self.assertRaises(login.Refused) as caught:
                await w.login(orca, account=w.acct['id'], tab='T1', task_label='t')
            self.assertEqual(caught.exception.code, 'owner_control')
        self.world(body, tabs={'T1': 'login', 'T2': 'elsewhere', 'T3': 'login-2fa'})

    def test_a_vault_outage_is_its_own_state_and_touches_nothing(self):
        async def body(w):
            w.vault.fail['pm.accounts'] = 'unavailable'
            r = await w.login(w.session('owner'), account=w.acct['id'], tab='T1', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('unavailable', 'vault_unavailable'))
            self.assertEqual(w.site.fills + w.site.submits, [])
            self.assertNotIn('cdp.send', [m for m in w.site.calls if m == 'cdp.send' and False])
            del w.vault.fail['pm.accounts']
            w.vault.fail['pm.fill'] = 'unavailable'
            r = await w.login(w.session('owner'), account=w.acct['id'], tab='T1', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('unavailable', 'vault_unavailable'))
            # The relay is needed only to ask for a code: an agent's login goes on without it, a code page cannot.
            w.relay.down = True
            del w.vault.fail['pm.fill']
            r = await w.login(w.session('orca_agent'), account=w.acct['id'], tab='T1', task_label='t')
            self.assertEqual(r['outcome'], 'success')
            r = await w.login(w.session('orca_agent'), account=w.acct['id'], tab='T2', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('challenge', 'relay_unavailable'))
        self.world(body, tabs={'T1': 'login', 'T2': 'login-2fa'})

    def test_a_long_login_answers_its_state_and_browser_login_or_browser_wait_follow_it(self):
        async def body(w):
            orca = w.session('orca_agent')
            r = await w.login(orca, wait_s=0.2, account=w.acct['id'], tab='T1', task_label='t')
            await w.pending('code')
            r = await w.login(orca, wait_s=0, login_id=r['login_id'])
            self.assertEqual((r['state'], r['outcome']), ('waiting_code', None))
            self.assertIn('login_id', r['message'])
            other = w.session('orca_agent')
            with self.assertRaises(login.Refused):
                await w.login(other, login_id=r['login_id'])
            seq = w.ctl.control.events.seq
            await w.deliver('code', value=CODE)
            done = await w.login(orca, login_id=r['login_id'])
            self.assertEqual(done['outcome'], 'success')
            events = w.ctl.control.events.since(seq, ['login'])
            self.assertEqual(events[-1]['change'], 'finished')
            self.assertEqual(events[-1]['outcome'], 'success')
            status = w.ctl.status()
            self.assertEqual(status['logins'][-1]['outcome'], 'success')
            self.assertIn({'target': 'T1', 'origin': A}, status['browser']['tabs'])
            w.nowhere(self, PASSWORD, CODE)
        self.world(body, tabs={'T1': 'login-2fa'})

    def test_the_mcp_tool_is_listed_and_answers_through_the_socket(self):
        async def body(w):
            from test_browser_controller import Client, payload
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.bind(str(w.d / 'owner-1'))
            sock.connect(str(w.d / 'c.sock'))
            reader, writer = await asyncio.open_unix_connection(sock=sock)
            c = Client(reader, writer)
            self.assertTrue((await c.hello(agent='test'))['ok'])
            tools = (await c.request('tools/list'))['result']['tools']
            [tool] = [t for t in tools if t['name'] == 'browser_login']
            self.assertLessEqual(len(tool['description']), 260)
            self.assertEqual(set(tool['inputSchema']['properties']),
                             {'account', 'entry', 'tab', 'task_label', 'login_id', 'wait_s'})
            self.assertEqual(tool['inputSchema']['required'], [], 'tab and task_label are checked by CE; account may '
                             'be left out')
            result = await c.tool('browser_login', {'account': w.acct['id'], 'tab': 'T1', 'task_label': 'check'})
            self.assertFalse(result['isError'])
            self.assertEqual(payload(result)['outcome'], 'success')
            refused = await c.tool('browser_login', {'account': 'not an account', 'tab': 'T1', 'task_label': 'x'})
            self.assertTrue(refused['isError'])
            self.assertEqual(payload(refused)['refused'], 'invalid')
            self.assertNotIn(PASSWORD, json.dumps(result) + json.dumps(refused))
            waited = await c.tool('browser_wait', {'events': ['login'], 'since': 0, 'timeout_s': 0})
            self.assertFalse(waited['isError'])
            c.close()
        self.world(body, listen=True)


class AuthWaitTests(Case):
    """AuthWaits as the login flows and the private viewer use it (findings F1, F6 and F2 of the facade review)."""

    def test_browser_wait_for_auth_events_sees_a_wait_change(self):
        # F1: a wait's change is an `auth` event (its own kind is wait_kind), so browser_wait {events: [auth]} matches.
        async def body(w):
            from test_browser_controller import Client, payload
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.bind(str(w.d / 'owner-1'))
            sock.connect(str(w.d / 'c.sock'))
            reader, writer = await asyncio.open_unix_connection(sock=sock)
            c = Client(reader, writer)
            self.assertTrue((await c.hello(agent='test'))['ok'])
            seq = w.ctl.control.events.seq
            task = w.start_login(w.session('orca_agent'), account=w.acct['id'], tab='T1', task_label='t')
            waited = payload(await c.tool('browser_wait', {'events': ['auth'], 'since': seq, 'timeout_s': 5}))
            [event] = waited['events']
            self.assertEqual({k: event[k] for k in ('kind', 'change', 'wait_kind')},
                             {'kind': 'auth', 'change': 'pending', 'wait_kind': 'code'})
            self.assertEqual(event['request_id'], next(iter(w.ctl.auth.waits)))
            await w.deliver('code', decision='decline')
            self.assertEqual((await task)['outcome'], 'declined')
            later = payload(await c.tool('browser_wait', {'events': ['auth'], 'since': event['seq'], 'timeout_s': 5}))
            self.assertEqual([(e['kind'], e['change']) for e in later['events']], [('auth', 'declined')])
            c.close()
        self.world(body, tabs={'T1': 'login-2fa'}, listen=True)

    def test_a_wait_answered_while_its_tab_was_checked_is_not_ended_for_its_tab(self):
        # F6: a delivery that finds the tab gone or navigated after its check ends the wait only while it is pending;
        # one that another delivery answered meanwhile stays answered (state, event and the value it carries).
        async def body(w):
            reg = dict(kind='code', account='/web/example/demo/', task_label='t', service_label='Example',
                       account_label='Demo', session=w.session('orca_agent'), target_id='T1',
                       loader_id=w.site.tabs['T1'].loader)
            for outcome in ('tab_gone', 'navigated'):
                with self.subTest(outcome=outcome):
                    wait = await w.ctl.auth.register(**reg)
                    checking, release = asyncio.Event(), asyncio.Event()
                    real, first = w.ctl.auth.observe, [True]

                    async def observe(target):
                        if first[0]:
                            first[0] = False
                            checking.set()
                            await release.wait()          # meanwhile the other delivery answers the wait
                            if outcome == 'tab_gone':
                                return None
                            return {'loader_id': 'L-moved'}
                        return await real(target)
                    w.ctl.auth.observe = observe
                    seq = w.ctl.control.events.seq
                    slow = asyncio.ensure_future(w.deliver('code', value=CODE, wait=wait))
                    await checking.wait()
                    self.assertEqual(await w.deliver('code', value=CODE, wait=wait), {'ok': True})
                    release.set()
                    self.assertEqual((await slow)['code'], 'not_pending')
                    w.ctl.auth.observe = real
                    self.assertEqual(wait.state, 'delivered')
                    self.assertEqual(wait.take().value, CODE)
                    self.assertEqual([e['change'] for e in w.ctl.control.events.since(seq, ['auth'])], ['delivered'])
            w.nowhere(self, CODE)
        self.world(body)

    def test_withdraw_closes_the_relays_prompt_and_says_when_it_was_answered(self):
        # F2/F5: one place tells the relay; `answered` makes the prompt say the owner answered in the private viewer.
        async def body(w):
            self.assertEqual(await w.ctl.auth.withdraw('r1', 'answered'), 'ok')
            self.assertEqual(await w.ctl.auth.withdraw('r2'), 'ok')
            self.assertEqual([r for r in w.relay.requests if r['op'] == 'auth.cancel'],
                             [{'v': 1, 'op': 'auth.cancel', 'request_id': 'r1', 'reason': 'answered'},
                              {'v': 1, 'op': 'auth.cancel', 'request_id': 'r2'}])
            with self.assertRaises(ValueError):
                await w.ctl.auth.withdraw('r3', 'because')
            w.relay.down = True
            self.assertEqual(await w.ctl.auth.withdraw('r4'), 'failed:RelayUnavailable')
        self.world(body)


class AutomaticLoginTests(Case):
    """PES #149 R10: the Default or a named entry, the account resolved from the tab's origin, "Stop and tell me" after
    a failure, and the login's outcome recorded for its entry without ever holding the login up."""

    def test_a_named_history_entry_is_filled_and_the_default_stays(self):
        async def body(w):
            held = w.vault.held('/web/example/demo/')
            held['entries'].append({'id': entry_id(), 'value': SECOND})
            default, second = w.vault.entries('/web/example/demo/')
            for kind in ('owner', 'hermes', 'orca_agent', 'coding_worker'):
                with self.subTest(kind=kind):
                    w.site.tabs['T1'] = Tab('T1', 'second-login')
                    r = await w.login(w.session(kind), account=w.acct['id'], entry=second, tab='T1', task_label='t')
                    self.assertEqual((r['outcome'], r['entry']), ('success', {'id': second, 'default': False}))
                    self.assertEqual(w.filled()[-1], ('password', SECOND))
                    [fill] = [c for c in w.vault.calls if c['operation'] == 'pm.fill' and c['field'] == 'PASSWORD'][-1:]
                    self.assertEqual((fill['entry'], fill['on_behalf']), (second, kind))
            self.assertEqual((held['default'], held['revision']), (default, 1),
                             'a success with a history entry never changes the Default')
            self.assertFalse([c for c in w.vault.calls if c['operation'] == 'pm.write'])
            await w.until(lambda: len(w.vault.login_results) == 4)
            self.assertEqual({(r[2], r[3]) for r in w.vault.login_results}, {(second, 'success')})
            # An entry of another account is refused before anything is filled or read.
            w.site.tabs['T1'] = Tab('T1', 'second-login')
            asked = len(w.vault.calls)
            [other] = w.vault.entries('/web/idp/demo/')
            r = await w.login(w.session('orca_agent'), account=w.acct['id'], entry=other, tab='T1', task_label='t')
            self.assertEqual((r['outcome'], r['signal'], r['entry']), ('refused', 'unknown_entry', None))
            self.assertFalse([c for c in w.vault.calls[asked:] if c['operation'] == 'pm.fill'])
            self.assertEqual(w.filled(), [('username', USERNAME), ('password', SECOND)] * 4)
            # An entry of the identity provider's account, named for an account that also signs in with its own
            # password: that page's password would be the account's Default, so nothing is filled.
            both = w.vault.add('/web/both/demo/', [A], idp=w.idp['id'], label='Both')
            w.site.tabs['T1'] = Tab('T1', 'second-login')
            asked = len(w.vault.calls)
            r = await w.login(w.session('orca_agent'), account=both['id'], entry=other, tab='T1', task_label='t')
            self.assertEqual((r['outcome'], r['signal'], r['entry']), ('refused', 'unknown_entry', None))
            self.assertIn('Both', r['message'])
            self.assertFalse([c for c in w.vault.calls[asked:] if c['operation'] == 'pm.fill'])
            self.assertEqual(w.filled(), [('username', USERNAME), ('password', SECOND)] * 4)
            # A vault answer for another entry than the one named is never filled.
            original = w.ctl.broker._call

            def other_entry(request):
                got = original(request)
                return dict(got, entry=default) if request.get('field') == 'PASSWORD' else got
            w.ctl.broker._call = other_entry
            w.site.tabs['T1'] = Tab('T1', 'second-login')
            filled = len(w.site.fills)
            r = await w.login(w.session('orca_agent'), account=w.acct['id'], entry=second, tab='T1', task_label='t')
            self.assertEqual((r['outcome'], r['signal'], r['entry']), ('unavailable', 'vault_malformed', None))
            self.assertEqual([f[3] for f in w.site.fills[filled:]], ['username'], 'the password was never filled')
            w.nowhere(self, PASSWORD, SECOND)
        self.world(body)

    def test_without_an_account_om_uses_the_one_account_that_lists_the_tabs_origin(self):
        async def body(w):
            solo = w.vault.add('/web/solo/demo/', [SOLO], label='Solo')
            app = w.vault.add('/web/app/demo/', [APP], alias=PROD, label='App')
            for kind, tab, account, alias in (('orca_agent', 'T1', solo, DEV), ('hermes', 'T2', app, PROD)):
                with self.subTest(kind=kind):
                    r = await w.login(w.session(kind), tab=tab, task_label='t')
                    self.assertEqual((r['outcome'], r['account']['id']), ('success', account['id']), r)
                    self.assertEqual({c['alias'] for c in w.vault.calls if c['operation'] == 'pm.fill'
                                      and c['origin'] == (SOLO if tab == 'T1' else APP)}, {alias})
            # Several accounts list A: none is picked, and the candidates name each one.
            await w.until(lambda: len(w.vault.login_results) == 2)
            asked = len(w.vault.calls)
            r = await w.login(w.session('orca_agent'), tab='T3', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('refused', 'ambiguous_account'))
            self.assertEqual(sorted(r['candidates'], key=lambda c: c['label']), [
                {'id': w.acct['id'], 'label': 'Demo', 'username': USERNAME, 'path': '/web/example/demo/'},
                {'id': w.framed['id'], 'label': 'Framed', 'username': USERNAME, 'path': '/web/framed/demo/'},
                {'id': w.passkey['id'], 'label': 'Passkey only', 'username': USERNAME, 'path': '/web/passkey/demo/'}])
            self.assertFalse([c for c in w.vault.calls[asked:] if c['operation'] != 'pm.accounts'],
                             'only metadata was read')
            # None lists the origin.
            r = await w.login(w.session('orca_agent'), tab='T4', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('refused', 'no_account'))
            self.assertEqual(w.filled('T3') + w.filled('T4'), [])
            # A partition that cannot be read may hold another match: nothing is picked.
            w.site.tabs['T1'] = Tab('T1', 'solo-login')
            w.vault.fail['pm.accounts'] = lambda request: 'unavailable' if request['alias'] == PROD else None
            r = await w.login(w.session('orca_agent'), tab='T1', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('unavailable', 'vault_unavailable'))
            # Named by its path too (4.5.0 security review R5): the unread partition may hold the same path.
            filled = len(w.filled('T1'))
            r = await w.login(w.session('orca_agent'), account='/web/solo/demo/', tab='T1', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('unavailable', 'vault_unavailable'))
            self.assertEqual(len(w.filled('T1')), filled, 'nothing more was filled')
            del w.vault.fail['pm.accounts']
            # The 4.4 signal for a path in both partitions has its own name now.
            w.vault.add('/web/solo/demo/', [SOLO], alias=PROD, label='Solo in prod')
            r = await w.login(w.session('orca_agent'), account='/web/solo/demo/', tab='T1', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('refused', 'ambiguous_path'))
            self.assertEqual(len(r['candidates']), 2)
            r = await w.login(w.session('orca_agent'), tab='T1', task_label='t')
            self.assertEqual((r['outcome'], r['signal'], len(r['candidates'])), ('refused', 'ambiguous_account', 2))
            self.assertEqual(w.relay.requests, [])
        self.world(body, tabs={'T1': 'solo-login', 'T2': 'app-login', 'T3': 'login', 'T4': 'elsewhere'})

    def test_a_failing_default_names_its_entry_changes_nothing_and_no_other_entry_is_tried(self):
        # OD6, "Stop and tell me": the Default fails; CE reports it, retries nothing, writes nothing. The owner names the
        # second entry, which works, and the Default is still the first.
        async def body(w):
            held = w.vault.held('/web/example/demo/')
            held['entries'].append({'id': entry_id(), 'value': SECOND})
            default, second = w.vault.entries('/web/example/demo/')
            before = json.dumps(held, sort_keys=True)
            r = await w.login(w.session('orca_agent'), account=w.acct['id'], tab='T1', task_label='t')
            self.assertEqual((r['outcome'], r['signal'], r['entry']),
                             ('failure', 'error_shown', {'id': default, 'default': True}))
            self.assertIn('which entry failed', r['message'])
            self.assertEqual([f[3:] for f in w.site.fills], [('username', USERNAME), ('password', PASSWORD)],
                             'the Default only: no other entry was tried')
            self.assertEqual(len(w.site.submits), 1, 'one submit')
            self.assertEqual(json.dumps(held, sort_keys=True), before, 'nothing changed')
            self.assertFalse([c for c in w.vault.calls if c['operation'] == 'pm.write'])
            await w.until(lambda: len(w.vault.login_results) == 1)
            self.assertEqual(w.vault.login_results[0][2:4], (default, 'failure'))
            r = await w.login(w.session('orca_agent'), account=w.acct['id'], entry=second, tab='T2', task_label='t')
            self.assertEqual((r['outcome'], r['entry']), ('success', {'id': second, 'default': False}))
            self.assertEqual(held['default'], default)
            w.nowhere(self, PASSWORD, SECOND)
        pages = {'demo-error': {'origin': A, 'fields': [field(166, 'username'), field(167, 'password')],
                                'submit': lambda site, tab, node: 'error' if PASSWORD in tab.values.values() else 'home'}}
        with patch.dict(PAGES, pages):
            self.world(body, tabs={'T1': 'demo-error', 'T2': 'second-login'})

    def test_the_outcome_is_recorded_for_its_entry_and_never_holds_or_fails_the_login(self):
        async def body(w):
            [default] = w.vault.entries('/web/example/demo/')
            # A record the vault refuses, and one that hangs: the login's outcome is the same, and comes at once.
            w.vault.fail['pm.login_result'] = 'unavailable'
            r = await w.login(w.session('orca_agent'), account=w.acct['id'], tab='T1', task_label='t')
            self.assertEqual(r['outcome'], 'success')
            await w.until(lambda: [c for c in w.vault.calls if c['operation'] == 'pm.login_result'])
            release = threading.Event()
            w.vault.fail['pm.login_result'] = lambda request: release.wait(10) and None
            started = time.monotonic()
            r = await w.login(w.session('hermes'), account=w.acct['id'], tab='T2', task_label='t')
            self.assertEqual(r['outcome'], 'success')
            self.assertLess(time.monotonic() - started, 5, 'the login did not wait for its record')
            self.assertEqual(w.vault.login_results, [], 'the record is still waiting')
            release.set()
            await w.until(lambda: len(w.vault.login_results) == 1)
            self.assertEqual(w.vault.login_results, [(DEV, '/web/example/demo/', default, 'success', 'hermes')])
            journal = (w.config.state / 'journal.jsonl').read_text()
            self.assertIn('"op": "login.result"', journal)
            self.assertIn('"outcome": "refused:unavailable"', journal)
            # A login that filled no password records nothing.
            del w.vault.fail['pm.login_result']
            for tab in ('T3', 'T4'):
                r = await w.login(w.session('orca_agent'), account=w.acct['id'], tab=tab, task_label='t')
                self.assertIn(r['outcome'], ('no_login_form', 'refused'))
            # Wait for all outcome/record tasks, so absence is checked after they have finished.
            await w.until(lambda: not w.ctl._tasks)
            self.assertEqual(len(w.vault.login_results), 1)
            self.assertEqual(len([c for c in w.vault.calls if c['operation'] == 'pm.login_result']), 2)
            w.nowhere(self, PASSWORD)
        self.world(body, tabs={'T1': 'login', 'T2': 'login', 'T3': 'blank', 'T4': 'elsewhere'})

    def test_failed_entry_is_refused_before_password_fill_with_china_time_and_exact_fix(self):
        from datetime import datetime

        failed_at = '2026-11-28T11:02:00Z'
        now_wall = datetime.fromisoformat(failed_at).timestamp() + 7200

        async def body(w):
            w.ctl.logins.wall = lambda: now_wall
            held = w.vault.held('/web/example/demo/')
            held['entries'].append({'id': entry_id(), 'value': SECOND})
            default, second = w.vault.entries('/web/example/demo/')
            held['entries'][0]['last_login'] = {'at': failed_at, 'outcome': 'failure', 'principal': 'orca_agent'}

            # Refused before password reaches the browser; exact signal, entry ID, short China time, exact fix text.
            r = await w.login(w.session('orca_agent'), account=w.acct['id'], tab='T1', task_label='t')
            self.assertEqual((r['outcome'], r['signal'], r['entry']), ('refused', 'login_failed_before', None))
            self.assertEqual((r['failed_entry'], r['failed_at']), (default, failed_at))
            self.assertIn(default, r['message'])
            self.assertIn('19:02', r['message'])
            self.assertNotIn(failed_at, r['message'], 'human message uses short China time, never UTC/ISO')
            self.assertIn("the owner adds a new entry or names another; "
                          "the outcome, signal and message are in the first worker's report.", r['message'])
            self.assertFalse([f for f in w.site.fills if f[3] == 'password'], 'no password sent to browser')
            self.assertEqual(w.site.submits, [])
            self.assertEqual(w.site.tabs['T1'].values, {}, 'unsubmitted username cleared')
            self.assertEqual(w.vault.login_results, [], 'refusal does not overwrite last_login')
            pw_fills = [c for c in w.vault.calls if c['operation'] == 'pm.fill' and c['field'] == 'PASSWORD']
            self.assertEqual(pw_fills[-1].get('browser_login'), True)

            # Another explicitly named non-failed entry is allowed.
            r = await w.login(w.session('orca_agent'), account=w.acct['id'], entry=second, tab='T2', task_label='t')
            self.assertEqual((r['outcome'], r['entry']), ('success', {'id': second, 'default': False}))

            # One owner retry grant is consumed on the first guarded login and denied on repeat.
            held['entries'][0]['login_retry'] = {'failed_at': failed_at, 'state': 'allowed'}
            r = await w.login(w.session('orca_agent'), account=w.acct['id'], tab='T1', task_label='t')
            self.assertEqual((r['outcome'], r['entry']), ('success', {'id': default, 'default': True}))
            self.assertEqual(held['entries'][0]['login_retry']['state'], 'consumed')
            w.site.tabs['T1'] = Tab('T1', 'login')
            r = await w.login(w.session('orca_agent'), account=w.acct['id'], tab='T1', task_label='t')
            self.assertEqual((r['outcome'], r['signal'], r['entry']), ('refused', 'login_failed_before', None))

            # SSO IdP failed entry refuses naming the IdP entry ID and allows another non-failed IdP entry.
            idp_held = w.vault.held('/web/idp/demo/')
            idp_held['entries'].append({'id': entry_id(), 'value': SECOND})
            idp_default, idp_second = w.vault.entries('/web/idp/demo/')
            idp_held['entries'][0]['last_login'] = {'at': '2026-11-25T11:02:00Z', 'outcome': 'failure',
                                                    'principal': 'hermes'}
            r = await w.login(w.session('hermes'), account=w.sso['id'], tab='T3', task_label='t')
            self.assertEqual((r['outcome'], r['signal'], r['failed_entry']), ('refused', 'login_failed_before', idp_default))
            self.assertIn('Wed 19:02', r['message'])
            w.site.tabs['T3'] = Tab('T3', 'sso-start')
            r = await w.login(w.session('hermes'), account=w.sso['id'], entry=idp_second, tab='T3', task_label='t')
            self.assertEqual((r['outcome'], r['entry']), ('failure', {'id': idp_second, 'default': False}))
            w.nowhere(self, PASSWORD, SECOND, IDP_PASSWORD)
        self.world(body, tabs={'T1': 'login', 'T2': 'second-login', 'T3': 'sso-start'})

class LanTests(Case):
    """PES #149 R12 (a), (d): plain http only on the private network, as Chromium reached it; the same credential rules
    as on https."""

    def world(self, body, tabs=None, listen=False):
        async def lan(w):
            w.lan = w.vault.add('/web/192-168-99-20-8080/demo/', [LAN], alias=PROD, label='Router')
            w.nas = w.vault.add('/web/nas-lan/demo/', [NAS], alias=PROD, label='NAS')
            await body(w)
        super().world(lan, tabs, listen)

    def test_a_private_http_origin_is_filled_when_chromium_reached_a_private_address(self):
        async def body(w):
            for kind, tab in (('orca_agent', 'T1'), ('hermes', 'T2')):
                with self.subTest(kind=kind):
                    r = await w.login(w.session(kind), tab=tab, task_label='the router')
                    self.assertEqual((r['outcome'], r['signal'], r['account']['id']), ('success', 'signed_in', w.lan['id']))
                    self.assertEqual(w.filled(tab), [('username', USERNAME), ('password', PASSWORD)])
            r = await w.login(w.session('coding_worker'), account=w.nas['id'], tab='T3', task_label='the NAS')
            self.assertEqual(r['outcome'], 'success', 'a .lan name Chromium reached at a unique local address')
            self.assertEqual({c['alias'] for c in w.vault.calls if c['operation'] == 'pm.fill'}, {PROD})
            w.nowhere(self, PASSWORD)
        self.world(body, tabs={'T1': 'lan-login', 'T2': 'lan-login', 'T3': 'nas-login'})

    def test_a_public_or_unknown_address_is_refused_before_anything_is_filled(self):
        async def body(w):
            cases = (('T1', None, 'address_unknown'), ('T1', '203.0.113.7', 'address_public'),
                     ('T1', '100.64.0.38', 'address_public'),          # the tailnet is not the private network
                     ('T1', 'fe80::1%eth0', 'address_public'),        # never with a zone
                     ('T1', '[fd00::9]', None),                       # brackets are only notation
                     ('T2', '198.51.100.4', 'address_public'))        # a .lan name that resolved to a public address
            for tab, address, signal in cases:
                with self.subTest(address=address):
                    page = 'lan-login' if tab == 'T1' else 'nas-login'
                    w.site.tabs[tab] = Tab(tab, page)
                    asked, filled = len(w.vault.calls), len(w.site.fills)
                    with patch.dict(w.site.pages, {page: dict(PAGES[page], address=address)}):
                        r = await w.login(w.session('orca_agent'), tab=tab, task_label='t')
                    if signal is None:
                        self.assertEqual(r['outcome'], 'success')
                        continue
                    self.assertEqual((r['outcome'], r['signal']), ('refused', signal))
                    self.assertEqual(w.site.fills[filled:], [], 'nothing was filled')
                    self.assertFalse([c for c in w.vault.calls[asked:] if c['operation'] == 'pm.fill'],
                                     'the vault was not even asked')
                    if signal == 'address_public':
                        self.assertEqual(r['address'], address)
            # A login form in a frame the browser loaded from a public address, inside a private page: refused too.
            portal = w.vault.add('/web/portal/demo/', [LAN, NAS], alias=PROD, label='Portal')
            r = await w.login(w.session('orca_agent'), account=portal['id'], tab='T3', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('refused', 'address_public'))
            self.assertEqual(w.filled('T3'), [])
            # A code page on such an origin: neither TOTP nor the owner is asked.
            r = await w.login(w.session('owner'), account=w.lan['id'], tab='T4', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('refused', 'address_unknown'))
            self.assertEqual(w.relay.asked(), [])
            # An account that lists a public plain http origin (no broker accepts one) is never filled there either.
            w.vault.add('/web/example-test/demo/', ['http://example.test'], alias=PROD, label='Public http')
            w.site.pages['public-http'] = dict(PAGES['lan-login'], origin='http://example.test', address='192.168.99.31')
            w.site.tabs['T5'] = Tab('T5', 'public-http')
            r = await w.login(w.session('orca_agent'), tab='T5', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('refused', 'address_public'))
            self.assertEqual(w.filled('T5'), [])
        self.world(body, tabs={'T1': 'lan-login', 'T2': 'nas-login', 'T3': 'lan-framed', 'T4': 'lan-code'})

    def test_lan_redaction_and_no_retry_are_as_on_https(self):
        async def body(w):
            r = await w.login(w.session('orca_agent'), account=w.lan['id'], tab='T1', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('failure', 'error_shown'))
            self.assertEqual(len(w.site.submits), 1, 'one submit, nothing retried')
            w.nowhere(self, PASSWORD, USERNAME)
        self.world(body, tabs={'T1': 'lan-error'})


class ReviewTests(Case):
    """Regressions for the independent review of the login flows (impl-b3b-report section 5)."""

    def test_a_fill_the_field_cut_short_is_emptied_without_submitting(self):
        async def body(w):
            r = await w.login(w.session('owner'), account=w.acct['id'], tab='T1', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('refused', 'fill_not_filled'))
            self.assertEqual(w.site.tabs['T1'].values, {}, 'the start of the password is not left in the page')
            self.assertEqual((r['cleared_fields'], sorted(w.site.tabs['T1'].cleared)), (2, [120, 121]))
            self.assertEqual(w.site.submits, [])
            # Best-effort cleanup reports a field that could not be emptied.
            w.site.tabs['T1'] = Tab('T1', 'login-short')
            w.site.hooks['page.clear_field'] = lambda params: (_ for _ in ()).throw(
                EngineError(-32001, 'not_cleared', {'refusal': 'not_cleared'}))
            r = await w.login(w.session('owner'), account=w.acct['id'], tab='T1', task_label='t')
            self.assertEqual((r['signal'], r['cleared_fields']), ('fill_not_filled', 0))
            w.nowhere(self, PASSWORD, PASSWORD[:8])
        self.world(body, tabs={'T1': 'login-short'})

    def test_a_logins_late_cleanup_clears_its_unsubmitted_field_after_resume(self):
        # A takeover between fills revokes the login; its late cleanup still clears its unsubmitted username.
        async def body(w):
            at_vault, vault_go = threading.Event(), threading.Event()
            cleaning, cleanup_go = asyncio.Event(), asyncio.Event()

            def hold(request):                       # the broker's thread: the password's vault call waits
                if request.get('field') == 'PASSWORD':
                    at_vault.set()
                    vault_go.wait(10)
            w.vault.fail['pm.fill'] = hold

            async def late(params):                  # the login's cleanup: its clear_field answers late
                cleaning.set()
                await cleanup_go.wait()
            w.site.hooks['page.clear_field'] = late
            task = w.start_login(w.session('orca_agent'), account=w.acct['id'], tab='T1', task_label='t')
            await w.until(at_vault.is_set)
            w.ctl.control.takeover('owner')
            vault_go.set()
            await asyncio.wait_for(cleaning.wait(), 10)
            w.site.tabs['T1'].typed = True
            self.assertEqual((await w.ctl.resume('owner'))['mode'], 'agents')
            cleanup_go.set()
            r = await task
            self.assertEqual((r['outcome'], r['cleared_fields'], w.site.tabs['T1'].cleared), ('cancelled', 1, [10]))
            w.site.go(w.site.tabs['T1'], 'home')
            w.nowhere(self, PASSWORD, USERNAME)
        self.world(body)

    def test_aborted_logins_after_resume_clear_only_their_unsubmitted_fields(self):
        # A refused fill and a truncated fill keep their own abort cleanup after owner hand-back.
        async def body(w):
            w.ctl.control.takeover('owner')
            w.site.tabs['T1'].typed = w.site.tabs['T2'].typed = True
            self.assertEqual((await w.ctl.resume('owner'))['mode'], 'agents')
            original = w.site.handle

            async def failing(method, params):      # T1's password fill fails after the username was filled
                if method == 'page.fill_secret' and params['target_id'] == 'T1' and 'S3ntinel' in params['value']:
                    raise EngineError(-32001, 'hidden', {'refusal': 'hidden'})
                return await original(method, params)
            w.site.handle = failing
            for tab, signal, cleared in (('T1', 'fill_hidden', [10]), ('T2', 'fill_not_filled', [120, 121])):
                r = await w.login(w.session('orca_agent'), account=w.acct['id'], tab=tab, task_label='t')
                self.assertEqual((r['outcome'], r['signal'], r['cleared_fields']), ('refused', signal, len(cleared)))
                self.assertEqual(sorted(w.site.tabs[tab].cleared), cleared)
            w.nowhere(self, PASSWORD, PASSWORD[:8], USERNAME)
        self.world(body, tabs={'T1': 'login', 'T2': 'login-short'})

    def test_an_explicit_retry_clears_only_its_unsubmitted_fields(self):
        # A retry explicitly requested by the owner still clears only what that retry did not submit.
        async def body(w):
            owner = w.session('owner')
            r = await w.login(owner, account=w.acct['id'], tab='T1', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('failure', 'error_shown'))
            original = w.site.handle

            async def failing(method, params):      # the retry's password fill fails after its username was filled
                if method == 'page.fill_secret' and 'S3ntinel' in params['value']:
                    raise EngineError(-32001, 'hidden', {'refusal': 'hidden'})
                return await original(method, params)
            w.site.handle = failing
            r = await w.login(owner, account=w.acct['id'], tab='T1', task_label='t')
            self.assertEqual((r['outcome'], r['signal'], r['cleared_fields']), ('refused', 'fill_hidden', 1))
            w.nowhere(self, PASSWORD, USERNAME)
        self.world(body, tabs={'T1': 'login-error'})

    def test_a_failed_or_lost_fill_reports_unknown_and_clears_earlier_fields(self):
        # A failed or lost fill reports unknown and clears the earlier username best effort.
        async def body(w):
            original = w.site.handle

            async def failing(method, params):
                if method == 'page.fill_secret' and 'S3ntinel' in params['value']:
                    if params['target_id'] == 'T1':
                        raise EngineError(-32002, 'failed', {'reason': 'injected'})
                    raise TimeoutError
                return await original(method, params)
            w.site.handle = failing
            owner = w.session('owner')
            for tab, signal in (('T1', 'fill_failed'), ('T2', 'fill_lost')):
                r = await w.login(owner, account=w.acct['id'], tab=tab, task_label='t')
                self.assertEqual((r['outcome'], r['signal'], r['cleared_fields']), ('unknown', signal, 1))
                self.assertEqual(w.site.tabs[tab].cleared, [10])
            w.nowhere(self, PASSWORD, USERNAME)
        self.world(body, tabs={'T1': 'login', 'T2': 'login'})

    def test_cleanup_keeps_a_submitted_password_and_clears_only_the_unsent_code(self):
        # The password was submitted on this document; a later refused code submit clears only the code (D5).
        async def body(w):
            tab = w.site.tabs['T1']

            def submit(params):
                tab.background = tab.page == 'spa2-code'
            w.site.hooks['page.submit'] = submit
            task = w.start_login(w.session('owner'), account=w.acct['id'], tab='T1', task_label='t')
            await w.pending('code')
            await w.deliver('code', value=CODE)
            r = await task
            self.assertEqual((r['outcome'], r['signal'], r['cleared_fields']), ('refused', 'submit_background_tab', 1))
            self.assertEqual(tab.loader, 'L-T1-1', 'still the first document')
            self.assertIn(PASSWORD, tab.values.values())
            w.nowhere(self, PASSWORD, CODE)
        self.world(body, tabs={'T1': 'spa2-login'})

    def test_r3_a_login_starts_on_the_accounts_own_page_and_fills_its_providers_password_there(self):
        async def body(w):
            orca = w.session('orca_agent')
            r = await w.login(orca, account=w.sso['id'], tab='T1', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('refused', 'starts_at_provider'))
            self.assertEqual((w.site.fills, w.relay.asked()), ([], []), 'nothing filled, nobody asked')
            r = await w.login(orca, account=w.sso['id'], tab='T2', task_label='t')
            self.assertEqual(r['outcome'], 'success')
            [idp_default] = w.vault.entries('/web/idp/demo/')
            self.assertEqual(r['entry'], {'id': idp_default, 'default': True}, 'the provider\'s entry was the one used')
            self.assertEqual(w.relay.asked(), [])
        self.world(body, tabs={'T1': 'idp-login', 'T2': 'sso-start'})

    def test_r4_no_other_input_runs_between_a_submit_and_the_next_step(self):
        async def body(w):
            owner, other = w.session('owner'), w.session('orca_agent')
            seen = []

            def look(params):
                # Every look at the password step, the settle after the username submit and the next step's own look.
                if w.site.tabs['T1'].page == 'pass-step':
                    flow = w.ctl.control.flow
                    try:
                        w.ctl.control.check(other, mutating=True)
                        seen.append('other input allowed')
                    except login.Refused as e:
                        seen.append(e.code)
                    seen.append(flow is not None and flow.session is owner)
            w.site.hooks['page.login_fields'] = look
            r = await w.login(owner, account=w.acct['id'], tab='T1', task_label='t')
            self.assertEqual(r['outcome'], 'success')
            self.assertGreaterEqual(len(seen), 4, 'the settle look and the next step\'s look')
            self.assertEqual(set(seen), {'credential_flow', True}, 'the login holds its flow from submit to next step')
            self.assertIsNone(w.ctl.control.flow)
            self.assertIsNone(w.ctl.control.lease, 'the lease the login took went with it')
        self.world(body, tabs={'T1': 'user-step'})

    def test_r5_a_new_page_with_an_error_or_off_the_origins_is_not_a_success(self):
        async def body(w):
            owner = w.session('owner')
            r = await w.login(owner, account=w.acct['id'], tab='T1', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('unknown', 'error_after_submit'))
            r = await w.login(owner, account=w.acct['id'], tab='T2', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('unknown', 'left_origins'))
            w.site.tabs['T2'] = Tab('T2', 'login-away-signed')
            r = await w.login(owner, account=w.acct['id'], tab='T2', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('success', 'signed_in'))
            # The owner's Done on a human step, with the tab now elsewhere: not a success either.
            task = w.start_login(owner, account=w.acct['id'], tab='T3', task_label='t')
            await w.pending('human')
            w.site.go(w.site.tabs['T3'], 'elsewhere-done')
            await w.deliver('human', decision='approve')
            self.assertEqual(((r := await task)['outcome'], r['signal']), ('unknown', 'owner_finished_unclear'))
        pages = {'elsewhere-done': {'origin': EVIL, 'fields': []},
                 'login-away-signed': {'origin': A, 'fields': [field(136, 'username'), field(137, 'password')],
                                       'submit': 'evil-signed-in'},
                 'evil-signed-in': {'origin': EVIL, 'fields': [], 'signals': {'signed_in': True}}}
        with patch.dict(PAGES, pages):
            self.world(body, tabs={'T1': 'login-locked', 'T2': 'login-away', 'T3': 'login-passkey'})

    def test_r7_a_totp_code_is_made_only_once_the_flow_holds(self):
        async def body(w):
            other = w.session('orca_agent')
            w.ctl.control.acquire(other, 'something else')
            w.vault.totp_codes = ['246810']
            with patch.object(w.ctl.control, 'begin_flow', wraps=w.ctl.control.begin_flow) as attempt:
                task = w.start_login(w.session('owner'), account=w.totp['id'], tab='T1', task_label='t')
                await w.until(lambda: attempt.called)
                self.assertFalse([c for c in w.vault.calls if c['operation'] == 'pm.totp'],
                                 'no code while another agent holds the browser')
                w.ctl.control.release(other)
                r = await task
            self.assertEqual((r['outcome'], r['totp']), ('success', 'used'))
            w.nowhere(self, '246810')
        self.world(body, tabs={'T1': 'totp-code'})

    def test_r10_sign_up_and_change_password_forms_are_never_filled(self):
        async def body(w):
            owner = w.session('owner')
            r = await w.login(owner, account=w.acct['id'], tab='T1', task_label='t')
            self.assertEqual(r['outcome'], 'success')
            self.assertEqual({f[2] for f in w.site.fills}, {132, 133}, 'the sign-in form, not the sign-up form')
            r = await w.login(owner, account=w.acct['id'], tab='T2', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('no_login_form', 'no_login_field'))
            self.assertFalse([f for f in w.site.fills if f[0] == 'T2'])
        self.world(body, tabs={'T1': 'signup-first', 'T2': 'change-password'})


# ======================================================================================================
# LIVE: the real engine, Chromium 154 and local fixture sites
# ======================================================================================================

LIVE_PASSWORD = 'Live-S3ntinel-Pw-4471'
LIVE_IDP_PASSWORD = 'Live-S3ntinel-IdP-9013'
LIVE_SECOND_PASSWORD = 'Live-S3ntinel-Two-2286'
LIVE_CODES = {'demo.user@example.test': '047392', 'second.user@example.test': '091827'}
#: The TOTP code of RFC 6238's seed at its own time 1111111111 (six digits, a leading zero), the fake clock's state.
LIVE_TOTP_TIME = 1111111111
LIVE_TOTP = '050471'
#: The fake clock's lead before that period begins: less than TOTP_MIN_VALID, so pm.totp waits for the period.
LIVE_TOTP_LEAD = 2
LIVE_SECOND = 'second.user@example.test'


def query_user(query):
    """The u= part of a code page's query, as the form posts it back."""
    import urllib.parse
    return urllib.parse.urlencode({'u': urllib.parse.parse_qs(query).get('u', [''])[0]})


def _html(title, body):
    return ('<!doctype html><meta charset=utf-8><title>' + title + '</title>' + body).encode()


def _form(action, user=True, password=True, button='Sign in', username=None):
    fields = ''
    if user:
        fields += ('<label>Email <input name=username type=email autocomplete=username'
                   + (' readonly value="' + username + '"' if username else '') + '></label> ')
    if password:
        fields += '<label>Password <input name=password type=password autocomplete=current-password></label> '
    return '<form method=post action="' + action + '">' + fields + '<button type=submit>' + button + '</button></form>'


SIGNED_IN = '<h1>Welcome</h1><p>You are signed in.</p><a href="/logout">Sign out</a>'
CODE_FORM = ('<form method=post action="{action}"><label>Code <input name=otp autocomplete=one-time-code '
             'inputmode=numeric maxlength=7></label> <button type=submit>Verify</button></form>')
# A 2FA dialog over a page with its own code box and text field (#1250); its field says what it is only in the text.
STEP_UP = ('<h1>Authorize device</h1><label>Device code <input name=user_code value="ABCD"></label>'
           '<label>Team <input name=username></label><div role=dialog id=d><h2>Two-factor authentication</h2>'
           '<p>Open your authenticator app and type the 6 digits it shows.</p><input id=c1 type=text>'
           '<p id=err role=alert class=error hidden></p><button id=go>Verify</button></div><script>'
           'const send = async () => { const r = await fetch("/api/step-up", {method: "POST", body: new URLSearchParams({otp: c1.value})});'
           ' if (r.ok) d.remove(); else { err.hidden = false; err.textContent = "Wrong code"; } };'
           'c1.addEventListener("keydown", e => { if (e.key === "Enter") send(); }); go.onclick = send;</script>')
# A page's own password form behind a dialog inside a dialog, with a cookie banner that is a dialog too (#1312).
SUDO = ('<h1>Mail server</h1><form method=post action="/smtp"><input name=username><input id=behind name=smtp type=password>'
        '<button>Save</button></form><div role=dialog><input name=cookies aria-label=Search></div>'
        '<div aria-modal=true><h2>Settings</h2><div role=dialog><h3>Confirm your password</h3>'
        '<form method=post action="/login"><input type=hidden name=username value="' + USERNAME + '">'
        '<input id=held name=password type=password><button>Confirm</button></form></div></div>')
# The same page form behind dialogs of web components, and login pages with closed drawers that ask for a password (#1312).
BEHIND = ('<form method=post action="/smtp"><input name=username><input id=behind name=smtp type=password>'
          '<button>Save</button></form>')
HELD = ('<form method=post action="/login"><input type=hidden name=username value="' + USERNAME + '">'
        '<input id=held name=password type=password><button>Confirm</button></form>')
SHADOW = '<script>x.attachShadow({mode: "open"}).innerHTML = %s</script>'
DIALOG_PAGES = {
    '/sudo-slot': BEHIND + '<div id=x>' + HELD + '</div>' + SHADOW % json.dumps('<div role=dialog><slot></slot></div>'),
    '/sudo-shadow': BEHIND + '<div role=dialog><div id=x></div></div>' + SHADOW % json.dumps(HELD),
    '/sudo-native': BEHIND + '<dialog id=d><div id=x></div></dialog>' + SHADOW % json.dumps(HELD)
                    + '<script>d.showModal()</script>',
}
DIALOG_PAGES['/sudo-inert'] = BEHIND + '<main inert><dialog id=d>' + HELD + '</dialog></main><script>d.showModal()</script>'
DIALOG_PAGES['/sudo-frame'] = BEHIND + '<iframe src="/held" style="position:absolute;left:-9999px"></iframe>'
# Dialogs that the page moves out of a frame after OS read them there: the password, and a two-factor code.
MOVED = {
    '/moved': HELD,
    '/moved-code': '<p>Enter the 6-digit code from your authenticator app</p><form method=post action="/code"><input id=held name=value></form>',
}
MOVE = 'document.body.append(document.querySelector("iframe").contentDocument.querySelector("[role=dialog]"))'
DRAWER = ('<div role=dialog aria-modal=true aria-hidden=true style="position:fixed;top:0;width:300px;height:100%%;%s">'
          '<form method=post action="/smtp"><input name=username><input name=smtp type=password></form></div>')
DRAWER_PAGES = {
    '/drawer': DRAWER % 'left:0;transform:translateX(-100%)',
    '/drawers': DRAWER % 'left:0;transform:translateX(-100%)' + DRAWER % 'right:0;transform:translateX(100%)',
}
# Dialogs beside a page's own password form (#1312), open, closed, scrolled away or moved aside: markup with %s for the
# dialog's form.
LAYOUTS = (
    '<div role=dialog style="position:fixed;top:0;left:0;background:white">%s</div>',
    '<div inert><dialog class=modal>%s</dialog></div>',
    '<div style="height:0;overflow:hidden"><div role=dialog style="position:absolute;top:80px;left:0;background:white">%s</div></div>',
    '<div role=dialog style="position:fixed;top:0;left:0;width:300px;transform:translateX(-100%%)">%s</div>',
    '<div role=dialog style="position:fixed;inset:0;pointer-events:none"><div style="position:absolute;right:0;'
    'transform:translateX(100%%)">%s</div></div>',
    # The reviews' cases: open but scrolled away, held by a part that moves with the page; closed without moving aside.
    '<div style="height:0;overflow:hidden"><div role=dialog style="position:absolute;top:80px;left:0">%s</div></div>'
    '<p style="height:3000px"><script>scrollTo(0, 1500)</script>',
    '<main style="display:block;transform:translateY(0);height:3000px"><div role=dialog style="position:fixed;top:50%%">%s</div></main>',
    '<div role=dialog style="position:fixed;left:0;right:0;bottom:0;transform:translateY(100%%)">%s</div>',
    '<div role=dialog style="position:fixed;top:300px;left:0;height:0;overflow:hidden;pointer-events:none">%s</div>',
    '<div role=dialog style="position:fixed;top:300px;left:0;width:0;overflow:hidden">%s</div>',
    '<div role=dialog style="position:fixed;top:300px;left:0;clip-path:inset(100%%)">%s</div>',
    '<div role=dialog style="position:absolute;left:100%%">%s</div>',
    '<div role=dialog inert>%s</div>',
    # Open, with the password field to the side: a step that slides in later, and drawn boxes over the real field.
    '<div role=dialog style="position:fixed;inset:0;background:white;overflow:hidden"><div style="width:200%%;display:flex">'
    '<div style="width:50%%">First step</div><div style="width:50%%">%s</div></div></div>',
    '<div role=dialog style="position:fixed;top:0;left:0;width:300px;height:300px;background:white"><div style='
    '"position:absolute;left:-9999px">%s</div></div>',
    # Pages scrolled to the side: by the body, by the window, and one without a width of its own.
    '<style>html{overflow:hidden;height:100%%}body{overflow:auto;height:100%%;margin:0}</style><div style="width:5000px">'
    '<div role=dialog style="width:300px">%s</div></div><script>document.body.scrollLeft = 2000</script>',
    '<style>html{overflow-y:scroll}body{overflow-x:hidden}</style><div role=dialog style="position:absolute;left:3000px;'
    'width:300px">%s</div>',
    '<div style="transform:translateY(0);width:4000px"><div role=dialog style="position:fixed;left:2500px;width:300px">%s'
    '</div></div>',
)
# A single-page login: its form names no method (GET by default), and the page's script sends it (FINALB-9).
JS_LOGIN = ('<form id=f><input id=u name=username type=email autocomplete=username> '
            '<input id=p name=password type=password autocomplete=current-password> <button>Sign in</button></form>'
            '<p id=err role=alert class=error hidden></p><script>'
            'f.addEventListener("submit", async e => { e.preventDefault();'
            ' const r = await fetch("/api/login", {method: "POST", body: new URLSearchParams({username: u.value, password: p.value})});'
            ' if (r.ok) location.href = "/home"; else { err.hidden = false; err.textContent = "Wrong email or password"; } });'
            '</script>')


class Fixture:
    """Two local sites: A (the service, on 127.0.0.1, also reachable as localhost for its framed form) and B (the
    identity provider, on localhost). They check credentials server-side and record outcomes, never values."""

    def __init__(self):
        import http.server
        import threading
        self.events = []
        self.passwords = {'demo.user@example.test': LIVE_PASSWORD, LIVE_SECOND: LIVE_SECOND_PASSWORD}
        #: /hold answers only once the test sets release: a page's synchronous request to it keeps the renderer busy.
        self.holding, self.release = threading.Event(), threading.Event()
        fixture = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def send(self, status, body=b'', location=None, cookie=None):
                self.send_response(status)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Cache-Control', 'no-store')
                if location:
                    self.send_header('Location', location)
                if cookie:
                    self.send_header('Set-Cookie', cookie + '; Path=/')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def form(self):
                import urllib.parse
                n = int(self.headers.get('Content-Length') or 0)
                return {k: v[0] for k, v in urllib.parse.parse_qs(self.rfile.read(n).decode(), keep_blank_values=True).items()}

            def cookie(self, name):
                for part in (self.headers.get('Cookie') or '').split(';'):
                    key, _, value = part.strip().partition('=')
                    if key == name:
                        import urllib.parse
                        return urllib.parse.unquote(value)
                return None

            def do_GET(self):
                fixture.get(self)

            def do_POST(self):
                fixture.post(self)

        self.servers = []
        for host in ('127.0.0.1', '127.0.0.1'):
            srv = http.server.ThreadingHTTPServer((host, 0), Handler)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            self.servers.append(srv)
        pa, pb = self.servers[0].server_address[1], self.servers[1].server_address[1]
        self.a, self.a_local, self.b = 'http://127.0.0.1:%d' % pa, 'http://localhost:%d' % pa, 'http://localhost:%d' % pb
        self.ports = {pa: 'A', pb: 'B'}

    def close(self):
        for srv in self.servers:
            srv.shutdown()
            srv.server_close()

    def site(self, h):
        return self.ports.get(h.server.server_address[1])

    def get(self, h):
        path, _, query = h.path.partition('?')
        site = self.site(h)
        if (site, path) == ('A', '/hold'):
            self.holding.set()
            self.release.wait(120)
            return h.send(200, b'released')
        pages = {
            ('A', '/login'): _html('login', _form('/login')),
            ('A', '/home'): _html('home', SIGNED_IN),
            ('A', '/user-first'): _html('step one', _form('/user-first', password=False, button='Next')),
            ('A', '/pass-step'): _html('step two', _form('/pass-step', username=h.cookie('u') or 'x')),
            ('A', '/login-js'): _html('js login', JS_LOGIN),
            ('A', '/step-up'): _html('authorize device', STEP_UP),
            ('A', '/sudo'): _html('mail server', SUDO),
            ('A', '/dialog-only'): _html('mail server', '<div role=dialog>' + HELD + '</div>'),
            **{('A', path): _html('moved', BEHIND + '<iframe srcdoc="%s"></iframe>' % html.escape('<div role=dialog>%s</div>' % body))
               for path, body in MOVED.items()},
            ('A', '/held'): _html('confirm', '<div role=dialog>' + HELD + '</div>'),
            **{('A', path): _html('mail server', body) for path, body in DIALOG_PAGES.items()},
            **{('A', path): _html('shop', drawers + _form('/login')) for path, drawers in DRAWER_PAGES.items()},
            **{('A', '/layout-%d' % i): _html('layout', layout % HELD + BEHIND + '<script>for (const d of '
                                              'document.querySelectorAll(".modal")) d.showModal()</script>')
               for i, layout in enumerate(LAYOUTS)},
            # DELTAB-4: a login form that sends its fields in the address (GET), which the history keeps.
            ('A', '/login-get'): _html('get login', _form('/login').replace('method=post', 'method=get')),
            ('A', '/framed'): _html('shop', '<h1>Shop</h1><iframe src="' + self.a_local + '/frame-login" width=520 '
                                            'height=160></iframe>'),
            ('A', '/frame-login'): _html('frame login', _form('/frame-login')),
            ('A', '/frame-done'): _html('frame done', '<p>Signed in inside the frame.</p>'),
            ('A', '/login-2fa'): _html('login 2fa', _form('/login-2fa')),
            # The user rides in the code page's own address: two tabs share the cookie jar, never a document.
            ('A', '/code'): _html('code', ('<p role=alert class=error>That code did not work.</p>' if 'bad=1' in query
                                           else '') + CODE_FORM.format(action='/code?' + html.escape(query_user(query)))),
            ('A', '/totp-login'): _html('totp login', _form('/totp-login')),
            ('A', '/totp-code'): _html('totp code', CODE_FORM.format(action='/totp-code')),
            ('A', '/sso-start'): _html('sso', _form('/sso-start', password=False, button='Continue')),
            ('A', '/short'): _html('short', _form('/login').replace('autocomplete=current-password>',
                                                                   'autocomplete=current-password maxlength=8>')),
            ('A', '/sso-done'): _html('sso done', SIGNED_IN),
            # A page that puts a value back whenever an input listener sees it empty.
            ('A', '/sticky'): _html('sticky', _form('/login') + '<script>const p = document.querySelector("[name=password]");'
                                              ' p.addEventListener("input", () => { if (!p.value) p.value = "kept-by-the-page"; });'
                                              '</script>'),
            ('B', '/idp'): _html('identity provider', _form('/idp', username=h.cookie('u') or 'idp.user@example.test')),
        }
        body = pages.get((site, path))
        h.send(200 if body else 404, body or b'')

    def post(self, h):
        site, path, form = self.site(h), h.path.partition('?')[0], h.form()
        user, password = form.get('username') or h.cookie('u'), form.get('password')
        good = password is not None and self.passwords.get(user) == password
        if (site, path) == ('A', '/login'):
            self.events.append('login ' + ('ok' if good else 'bad'))
            return h.send(303, location='/home') if good else h.send(200, _html('login', '<p role=alert class=error>'
                                                                                         'Wrong email or password</p>'
                                                                         + _form('/login')))
        if (site, path) == ('A', '/api/login'):
            self.events.append('js ' + ('ok' if good else 'bad'))
            return h.send(200 if good else 401)
        if (site, path) == ('A', '/api/step-up'):
            ok = form.get('otp') == CODE
            self.events.append('step-up ' + ('ok' if ok else 'bad'))
            return h.send(200 if ok else 401)
        if (site, path) == ('A', '/user-first'):
            import urllib.parse
            return h.send(303, location='/pass-step', cookie='u=' + urllib.parse.quote(form.get('username', '')))
        if (site, path) == ('A', '/pass-step'):
            self.events.append('steps ' + ('ok' if good else 'bad'))
            return h.send(303, location='/home' if good else '/pass-step')
        if (site, path) == ('A', '/frame-login'):
            self.events.append('frame ' + ('ok' if good else 'bad'))
            return h.send(303, location='/frame-done' if good else '/frame-login')
        if (site, path) in (('A', '/login-2fa'), ('A', '/totp-login')):
            import urllib.parse
            self.events.append(path[1:] + ' ' + ('ok' if good else 'bad'))
            nxt = '/code?' + urllib.parse.urlencode({'u': user or ''}) if path == '/login-2fa' else '/totp-code'
            return h.send(303, location=nxt if good else path, cookie='u=' + urllib.parse.quote(user or ''))
        if (site, path) == ('A', '/code'):
            import urllib.parse
            user = urllib.parse.parse_qs(h.path.partition('?')[2]).get('u', [''])[0]
            ok = form.get('otp') == LIVE_CODES.get(user)
            self.events.append('code ' + ('ok' if ok else 'bad') + ' ' + user.partition('.')[0])
            return h.send(303, location='/home' if ok else '/code?bad=1&' + urllib.parse.urlencode({'u': user}))
        if (site, path) == ('A', '/totp-code'):
            ok = form.get('otp') == LIVE_TOTP
            self.events.append('totp ' + ('ok' if ok else 'bad'))
            return h.send(303, location='/home' if ok else '/totp-code?bad=1')
        if (site, path) == ('A', '/sso-start'):
            import urllib.parse
            return h.send(303, location=self.b + '/idp', cookie='u=' + urllib.parse.quote(form.get('username', '')))
        if (site, path) == ('B', '/idp'):
            ok = password == LIVE_IDP_PASSWORD
            self.events.append('idp ' + ('ok' if ok else 'bad'))
            return h.send(303, location=self.a + '/sso-done' if ok else '/idp')
        h.send(404)


class FixtureVault(FakeVault):
    """The fake vault for the live run; pm.totp computes the code with om_password_manager.totp_code (python-pyotp
    stood in for by the RFC 6238 stand-in) on a fake clock, and refuses while the clock is not synced.

    The fake clock starts LIVE_TOTP_LEAD seconds before the period of RFC 6238's time 1111111111 begins, closer to
    the end of its own period than TOTP_MIN_VALID: pm.totp must wait for the next period (its fake sleep moves the
    clock) and hand out that period's code, the one the site expects. A clock left in the earlier period would give
    the earlier code (081804), which the site rightly rejects."""

    def __init__(self):
        super().__init__()
        self.synced = True
        self.slept = []

    def call(self, request):
        if request['operation'] == 'pm.totp':
            self.calls.append(dict(request))
            if not self.synced:
                raise s.Coded('clock_unsynchronized')
            from test_password_manager import RFC6238_SEED, fake_pyotp
            now = [float(LIVE_TOTP_TIME - LIVE_TOTP_TIME % 30 - LIVE_TOTP_LEAD)]

            def sleep(seconds):
                self.slept.append(seconds)
                now[0] += seconds
            with patch.dict(sys.modules, {'pyotp': fake_pyotp()}):
                code, left = pm.totp_code(RFC6238_SEED, clock=lambda: now[0], sleep=sleep)
            return {'code': code, 'valid_for_s': left, 'account_id': 'x'}
        return super().call(request)


def live_engine_modules() -> pathlib.Path:
    """The engine's node_modules for the live tests: OM_BROWSER_ENGINE_MODULES (the engine's own variable), else the
    installed tree the controller uses (Config.engine_modules). Never a task's scratch folder, which goes away."""
    return pathlib.Path(os.environ.get('OM_BROWSER_ENGINE_MODULES') or Config().engine_modules)


class EngineModulesTests(unittest.TestCase):
    def test_the_live_login_test_finds_the_engine_by_its_variable_or_the_installed_tree(self):
        # REL-5: never a hard-coded task scratch path, which would make OM_LIVE_TESTS=1 skip silently once cleaned.
        with patch.dict(os.environ, {'OM_BROWSER_ENGINE_MODULES': '/opt/engine/node_modules'}):
            self.assertEqual(live_engine_modules(), pathlib.Path('/opt/engine/node_modules'))
        with patch.dict(os.environ):
            os.environ.pop('OM_BROWSER_ENGINE_MODULES', None)
            self.assertEqual(live_engine_modules(), Config().engine_modules)
        self.assertNotIn('.cache/om/tasks', pathlib.Path(__file__).read_text().split('class LiveLoginTests')[1])


class BrowserLoginSourceTests(unittest.TestCase):
    def test_live_login_methods_reference_only_defined_globals(self):
        path = pathlib.Path(__file__)
        module = symtable.symtable(path.read_text(), str(path), 'exec')
        live_class = module.lookup(LiveLoginTests.__name__).get_namespace()
        known_globals = vars(builtins).keys() | globals().keys()
        missing = []
        scopes = [live_class]
        while scopes:
            scope = scopes.pop()
            for symbol in scope.get_symbols():
                if symbol.is_global() and symbol.is_referenced() and symbol.get_name() not in known_globals:
                    missing.append(f'{scope.get_name()} (line {scope.get_lineno()}): {symbol.get_name()}')
            scopes.extend(scope.get_children())
        self.assertEqual(sorted(missing), [], 'undefined global names in the live login tests')


@requires_live
class LiveLoginTests(unittest.TestCase):
    """The real engine (kit/browser/engine) against Chromium 154 on a scratch Xvfb, behind the engine's test launcher,
    driven by the real controller; local fixture sites; a fake vault and relay in this process (no real account,
    site, vault or Telegram). The engine's modules: OM_BROWSER_ENGINE_MODULES, else the installed tree. Its folder is
    under OM_LIVE_SCRATCH (or TMPDIR). Everything it starts is stopped; OM_LIVE_KEEP=1 keeps the folder."""
    CHROMIUM = pathlib.Path('/usr/lib/chromium/chromium')

    def setUp(self):
        import shutil
        self.MODULES = live_engine_modules()
        if not (self.MODULES.is_dir() and self.CHROMIUM.exists() and shutil.which('Xvfb') and shutil.which('node')):
            self.skipTest('needs the engine modules (OM_BROWSER_ENGINE_MODULES, or ' + str(self.MODULES)
                          + '), Chromium, Xvfb and node')
        self.work = pathlib.Path(tempfile.mkdtemp(prefix='live-', dir=os.environ.get('OM_LIVE_SCRATCH') or None))
        self.procs, self.report = [], {}

    def tearDown(self):
        import shutil
        for proc in reversed(self.procs):
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(15)
                except Exception:
                    proc.kill()
                    proc.wait()
        if os.environ.get('OM_LIVE_REPORT'):
            pathlib.Path(os.environ['OM_LIVE_REPORT']).write_text(json.dumps(self.report, indent=1))
        if not os.environ.get('OM_LIVE_KEEP'):
            shutil.rmtree(self.work, ignore_errors=True)

    def spawn(self, argv, **kw):
        import subprocess
        proc = subprocess.Popen(argv, **kw)
        self.procs.append(proc)
        return proc

    def display(self):
        # The Orca sandbox presets DISPLAY=:99 for its own Xvfb: never that one, nor any display in use.
        for n in range(150, 200):
            if not os.path.exists('/tmp/.X11-unix/X%d' % n) and not os.path.exists('/tmp/.X%d-lock' % n):
                return n
        self.skipTest('no free display')

    def start_browser(self, sock):
        import subprocess
        n = self.display()
        self.spawn(['Xvfb', ':%d' % n, '-screen', '0', '1280x800x24', '-nolisten', 'tcp'],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 10
        while not os.path.exists('/tmp/.X11-unix/X%d' % n):
            self.assertLess(time.monotonic(), deadline, 'Xvfb did not start')
            time.sleep(0.05)
        profile = self.work / 'profile'
        (profile / 'Default').mkdir(parents=True)
        (profile / 'Default/Preferences').write_text(json.dumps({'credentials_enable_service': False}))
        log = open(self.work / 'launcher.log', 'w')
        self.addCleanup(log.close)
        launcher = self.spawn(['node', str(ROOT / 'kit/browser/engine/test/live/launcher.js'), '--chromium', str(self.CHROMIUM),
                               '--user-data-dir', str(profile), '--socket', str(sock), '--display', ':%d' % n,
                               '--modules', str(self.MODULES), '--reset-on-disconnect', '--log', str(self.work / 'chromium.log')],
                              stdout=subprocess.PIPE, stderr=log)
        self.addCleanup(launcher.stdout.close)
        self.assertIn(b'"ready":true', launcher.stdout.readline().replace(b' ', b''))
        self.report['display'] = ':%d' % n

    def test_logins_against_fixture_sites(self):
        asyncio.run(self.drive())

    async def drive(self):
        site = Fixture()
        self.addCleanup(site.close)
        sock = self.work / 'cdp.sock'
        self.start_browser(sock)
        home = self.work / 'home'
        for sub in ('Downloads/om-browser', '.local/state'):
            (home / sub).mkdir(parents=True)
        config = Config(cert_window_reader=lambda: ([], 0.0), state=home / '.local/state/om-browser', downloads=home / 'Downloads/om-browser', home=home,
                        cdp_endpoint='ws+unix://' + str(sock) + ':/devtools/browser', node=pathlib.Path('/usr/bin/node'),
                        engine=ROOT / 'kit/browser/engine/engine.js', engine_modules=self.MODULES,
                        guide=ROOT / 'kit/browser/guide.md', relay_socket=self.work / 'relay.sock', connect_timeout_ms=20000,
                        display=':0', xauthority=self.work / 'none')
        vault, relay, logs = FixtureVault(), FakeRelay(), []
        a, b, a_local = site.a, site.b, site.a_local
        demo = vault.add('/web/demo/one/', [a], password=LIVE_PASSWORD, label='Demo')
        second = vault.add('/web/demo/two/', [a], password=LIVE_SECOND_PASSWORD, username=LIVE_SECOND, label='Second')
        idp = vault.add('/web/idp/one/', [b], password=LIVE_IDP_PASSWORD, username='idp.user@example.test', label='IdP')
        # PM-4: an SSO account as the vault holds one, without an invented local password.
        sso = vault.add('/web/sso/one/', [a], password=None, auth='sso', idp=idp['id'], label='SSO app')
        framed = vault.add('/web/framed/one/', [a, a_local], password=LIVE_PASSWORD, label='Framed')
        totp = vault.add('/web/totp/one/', [a], password=LIVE_PASSWORD, totp_auto=True, totp=True, label='Totp')
        step_up = vault.add('/web/stepup/one/', [a], password=None, label='Step up')
        ctl = server.Controller(config, relay=relay, broker=Broker(vault.call), log_fn=logs.append)
        task = asyncio.get_running_loop().create_task(ctl.run([], signals=False))
        results, n = [], [0]

        async def until(cond, timeout=60.0):
            deadline = time.monotonic() + timeout
            while not await cond():
                self.assertLess(time.monotonic(), deadline, 'timed out')
                await asyncio.sleep(0.1)

        async def connected():
            return ctl.engine.state == 'connected'

        def session(kind):
            n[0] += 1
            sess = Session('live-' + kind + str(n[0]), P(kind))
            ctl.sessions[sess.id] = sess
            return sess

        async def tab(path):
            got = await ctl.engine.call('cdp.send', {'target': 'browser', 'method': 'Target.createTarget',
                                                     'params': {'url': a + path}}, timeout=30)
            target = got['result']['targetId']

            async def loaded():
                try:
                    f = await ctl.engine.call('page.login_fields', {'target_id': target}, timeout=20)
                except EngineError:
                    return False
                return f.get('origin') == a and f['signals'].get('ready') and (f['fields'] or 'home' in path)
            await until(loaded, 30)
            return target

        async def log_in(sess, target, account, wait_s=50, **extra):
            r = await ctl.logins.tool(sess, {'account': account['id'], 'tab': target, 'task_label': 'the live check',
                                             'wait_s': wait_s, **extra})
            results.append(r)
            return r

        async def pending(kind, count=1):
            async def found():
                return len([w for w in ctl.auth.waits.values() if w.state == 'pending' and w.kind == kind]) >= count
            await until(found, 60)
            return [w for w in ctl.auth.waits.values() if w.state == 'pending' and w.kind == kind]

        async def deliver(wait, value=None, decision=None):
            reply = await ctl.auth.deliver({'v': 1, 'op': 'auth.deliver', 'request_id': wait.request_id,
                                            'kind': wait.kind, 'value': value, 'decision': decision, 'update_id': 7})
            results.append(reply)
            return reply

        try:
            await until(connected, 90)
            owner, orca = session('owner'), session('orca_agent')
            seen = {}

            # 1. A simple login (the owner: no question).
            t = await tab('/login')
            r = await log_in(owner, t, demo)
            seen['simple'] = r
            self.assertEqual((r['outcome'], r['signal']), ('success', 'signed_in'), r)
            self.assertEqual(site.events[-1], 'login ok')

            # 1b. A login form that sends its fields in the address (GET): refused before anything is filled.
            t = await tab('/login-get')
            r = await log_in(owner, t, demo)
            seen['get_form'] = r
            self.assertEqual((r['outcome'], r['signal'], r['steps']), ('refused', 'get_form', []), r)
            empty = await ctl.engine.call('cdp.send', {'target': t, 'method': 'Runtime.evaluate', 'params': {
                'expression': '[...document.querySelectorAll("input")].every((i) => i.value === "")', 'returnByValue': True}},
                timeout=30)
            self.assertIs(empty['result']['result'].get('value'), True, 'nothing was filled')
            self.assertEqual(site.events, ['login ok'], 'nothing was submitted')

            # 1c. A 2FA dialog over a page with other fields, for an account without a password (#1250).
            t = await tab('/step-up')
            running = asyncio.get_running_loop().create_task(log_in(owner, t, step_up))
            await deliver((await pending('code'))[0], value=CODE)
            r = await running
            seen['step_up'] = r
            self.assertEqual((r['outcome'], [x['step'] for x in r['steps']]), ('success', ['code', 'submit']), r)
            self.assertEqual(site.events[-1], 'step-up ok')
            behind = await ctl.engine.call('cdp.send', {'target': t, 'method': 'Runtime.evaluate', 'params': {
                'expression': '[...document.querySelectorAll("input")].map(i => i.value).join("|")', 'returnByValue': True}},
                timeout=30)
            self.assertEqual(behind['result']['result'].get('value'), 'ABCD|', 'the page behind the dialog is untouched')

            # 1d. A password dialog beside the page's own password form (#1312), also in web components, a hidden frame,
            # closed panels and every layout: nothing is filled or sent. The innermost dialog holds the field.
            t = await tab('/sudo')
            fields = (await ctl.engine.call('page.login_fields', {'target_id': t}))['fields']
            self.assertEqual({f['attributes'].get('id'): f.get('dialog_index') for f in fields if f['kind'] == 'password'},
                             {'behind': None, 'held': 1})
            for path in ('/sudo', *DIALOG_PAGES, *DRAWER_PAGES, *('/layout-%d' % i for i in range(len(LAYOUTS)))):
                t, before = await tab(path), len(site.events)
                r = await log_in(owner, t, demo)
                seen[path] = r
                self.assertEqual((r['outcome'], r['signal'], r['steps'], site.events[before:]),
                                 ('refused', 'ambiguous_dialog', [], []), (path, r))

            # A dialog that was read in a frame and then moved into the page is a dialog there.
            for path in MOVED:
                t, before = await tab(path), len(site.events)
                await ctl.engine.call('page.login_fields', {'target_id': t})
                await ctl.engine.call('cdp.send', {'target': t, 'method': 'Runtime.evaluate', 'params': {'expression': MOVE}},
                                      timeout=30)
                got = (await ctl.engine.call('page.login_fields', {'target_id': t}))['fields']
                held = [(f.get('dialog'), f.get('dialog_code', False)) for f in got if f['attributes'].get('id') == 'held']
                self.assertEqual(held, [(True, path == '/moved-code')], path)
                if path == '/moved':
                    r = await log_in(owner, t, demo)
                    seen[path] = r
                    self.assertEqual((r['outcome'], r['signal'], r['steps'], site.events[before:]),
                                     ('refused', 'ambiguous_dialog', [], []), r)

            # 1e. The same dialog as the page's only login box is used.
            t = await tab('/dialog-only')
            r = await log_in(owner, t, demo)
            seen['dialog-only'] = r
            self.assertEqual((r['outcome'], [x['step'] for x in r['steps']], site.events[-1]),
                             ('success', ['password', 'submit'], 'login ok'), r)

            # 2. Username first, across two documents.
            t = await tab('/user-first')
            r = await log_in(owner, t, demo)
            seen['username_first'] = r
            self.assertEqual(r['outcome'], 'success', r)
            self.assertEqual([x['step'] for x in r['steps']], ['username', 'submit', 'password', 'submit'])

            # 3. A provider redirect to the enrolled identity provider (another origin), and back.
            t = await tab('/sso-start')
            r = await log_in(owner, t, sso)
            seen['idp'] = r
            self.assertEqual(r['outcome'], 'success', r)
            self.assertEqual([(x['step'], x['origin']) for x in r['steps'] if x['step'] != 'submit'],
                             [('username', a), ('password', b)])
            self.assertEqual(site.events[-1], 'idp ok')

            # 4. A login form in a cross-site frame (an out-of-process iframe), filled for the frame's origin.
            t = await tab('/framed')
            r = await log_in(owner, t, framed)
            seen['iframe'] = r
            self.assertEqual(r['outcome'], 'success', r)
            self.assertEqual({x['origin'] for x in r['steps']}, {a_local})
            self.assertEqual(site.events[-1], 'frame ok')

            # 5. A failed login: the site shows an error on the same document; nothing is retried.
            vault.set_default_value('/web/demo/two/', 'Live-wrong-password')
            t = await tab('/login-js')
            r = await log_in(owner, t, second)
            seen['failure'] = r
            self.assertEqual((r['outcome'], r['signal']), ('failure', 'error_shown'), r)
            self.assertEqual(site.events.count('js bad'), 1)
            vault.set_default_value('/web/demo/two/', LIVE_SECOND_PASSWORD)

            # 6. A code challenge, answered with a leading-zero code (an Orca agent: the code is the only question).
            t = await tab('/login-2fa')
            started = asyncio.get_running_loop().create_task(log_in(orca, t, demo))
            [code] = await pending('code')
            self.assertEqual(await deliver(code, value=LIVE_CODES['demo.user@example.test']), {'ok': True})
            r = await started
            seen['code'] = r
            self.assertEqual(r['outcome'], 'success', r)
            self.assertEqual(site.events[-2:], ['login-2fa ok', 'code ok demo'])

            # 7. TOTP for an enrolled account, at the fake clock's time; then with the clock unsynchronized the owner
            #    is asked instead.
            t = await tab('/totp-login')
            r = await log_in(owner, t, totp)
            seen['totp'] = r
            self.assertEqual((r['outcome'], r['totp']), ('success', 'used'), r)
            self.assertEqual(site.events[-1], 'totp ok')
            self.assertEqual(len(vault.slept), 1, 'the code about to expire was not handed out')
            vault.synced = False
            t = await tab('/totp-login')
            started = asyncio.get_running_loop().create_task(log_in(owner, t, totp))
            [code] = await pending('code')
            await deliver(code, value=LIVE_TOTP)
            r = await started
            seen['totp_unsynced'] = r
            self.assertEqual((r['outcome'], r['totp']), ('success', 'clock_unsynchronized'), r)

            # 8. An Orca agent logs in with the Default and nobody is asked (PES #149 OD3).
            t = await tab('/login')
            asked = len(relay.requests)
            r = await log_in(orca, t, demo)
            seen['agent'] = r
            self.assertEqual((r['outcome'], r['entry']['default']), ('success', True), r)
            self.assertEqual(relay.requests[asked:], [], 'nobody was asked')
            self.assertEqual(site.events[-1], 'login ok')

            # 10. Two outstanding code waits on two tabs; each code goes to its own tab, answered in reverse order.
            one, two = await tab('/login-2fa'), await tab('/login-2fa')
            first = asyncio.get_running_loop().create_task(log_in(owner, one, demo))
            other = session('owner')
            again = asyncio.get_running_loop().create_task(log_in(other, two, second))
            waits = {w.target_id: w for w in await pending('code', 2)}
            self.assertEqual(set(waits), {one, two})
            await deliver(waits[two], value=LIVE_CODES[LIVE_SECOND])
            await deliver(waits[one], value=LIVE_CODES['demo.user@example.test'])
            r1, r2 = await first, await again
            seen['two_waits'] = [r1, r2]
            self.assertEqual((r1['outcome'], r2['outcome']), ('success', 'success'), (r1, r2, site.events[-6:]))
            self.assertEqual(sorted(site.events[-2:]), ['code ok demo', 'code ok second'])
            # The first tab is in the background (the second opened after it): Chromium drops key events for a document
            # that loaded there, so its forms go out through their own submit controls; the shown tab presses Enter.
            self.assertEqual({x.get('method') for x in r1['steps'] if x['step'] == 'submit'}, {'control'})
            self.assertEqual({x.get('method') for x in r2['steps'] if x['step'] == 'submit'}, {'enter'})

            # 11. A navigation invalidates a pending fill: the code page reloads while the owner is asked.
            t = await tab('/login-2fa')
            started = asyncio.get_running_loop().create_task(log_in(owner, t, demo))
            [code] = await pending('code')
            await ctl.engine.call('cdp.send', {'target': t, 'method': 'Page.reload', 'params': {}}, timeout=20)

            async def reloaded():
                f = await ctl.engine.call('page.observe', {'target_id': t}, timeout=10)
                return f['loader_id'] != code.loader_id
            await until(reloaded, 20)
            reply = await deliver(code, value=LIVE_CODES['demo.user@example.test'])
            self.assertEqual(reply['code'], 'navigated')
            r = await started
            seen['navigation'] = r
            self.assertEqual((r['outcome'], r['signal']), ('invalidated', 'navigated'), r)

            # 12. A password field that takes fewer characters than the saved password (maxlength): the fill is refused,
            #     the part that went in is emptied, nothing is submitted.
            t = await tab('/short')
            before = list(site.events)
            r = await log_in(owner, t, demo)
            seen['short_field'] = r
            self.assertEqual((r['outcome'], r['signal']), ('refused', 'fill_not_filled'), r)
            got = await ctl.engine.call('cdp.send', {'target': t, 'method': 'Runtime.evaluate', 'params': {
                'expression': 'document.querySelector("input[type=password]").value.length', 'returnByValue': True}},
                timeout=10)
            self.assertEqual(got['result']['result']['value'], 0, 'the start of the password is not left in the page')
            self.assertEqual(site.events, before, 'nothing was submitted')

            # Nothing secret anywhere but the pages: results, status, events, journal, state, logs, relay, vault log.
            blobs = {'results': json.dumps(results), 'status': json.dumps(ctl.status()), 'logs': '\n'.join(logs),
                     'events': json.dumps(list(ctl.control.events.items)), 'relay': json.dumps(relay.requests),
                     'vault': json.dumps(vault.calls)}
            for path in config.state.rglob('*'):
                if path.is_file():
                    blobs[str(path)] = path.read_text(errors='replace')
            for value in (LIVE_PASSWORD, LIVE_IDP_PASSWORD, LIVE_SECOND_PASSWORD, LIVE_TOTP, *LIVE_CODES.values()):
                for name, blob in blobs.items():
                    self.assertNotIn(value, blob, name)
            self.report.update({'engine': ctl.engine.status(), 'events': list(site.events),
                                'outcomes': {k: ([x['outcome'] for x in v] if isinstance(v, list) else
                                                 {'outcome': v['outcome'], 'signal': v['signal'],
                                                  'steps': v['steps'], 'entry': v.get('entry'),
                                                  'totp': v.get('totp')}) for k, v in seen.items()}})
        finally:
            ctl.stop()
            await asyncio.wait_for(task, 30)

    def test_a_viewer_fill_held_by_a_page_alert_has_ended_before_agents_get_control_in_chromium(self):
        asyncio.run(self.drive_held_fill('alert'))

    def test_a_viewer_fill_held_by_a_busy_page_puts_nothing_in_after_resume_in_chromium(self):
        asyncio.run(self.drive_held_fill('request'))

    async def drive_held_fill(self, blocker, fill_timeout=2.0):
        """VIEWER-1, live: the password field's focus handler holds the engine's page.fill_secret in DOM.focus, with an
        alert (the reviewer's case) or a synchronous request the fixture answers only when the test says. The
        controller's wait for the fill's answer (FILL_TIMEOUT, shortened to fill_timeout here; the engine's own CDP
        deadlines stay as they are) ends first, and the owner resumes. The engine that held the fill is killed and has
        exited before Resume gives agents control. A request released afterwards puts no password in. An alert opened
        before an engine attached can be closed only by a person (no CDP client attached later can), so no engine
        connects while it is open; before this fix the old engine stayed, and closing the alert through it put the
        password in (the reviewer's probe)."""
        site = Fixture()
        self.addCleanup(site.close)
        sock = self.work / 'cdp.sock'
        self.start_browser(sock)
        home = self.work / 'home'
        for sub in ('Downloads/om-browser', '.local/state'):
            (home / sub).mkdir(parents=True)
        config = Config(cert_window_reader=lambda: ([], 0.0), state=home / '.local/state/om-browser', downloads=home / 'Downloads/om-browser', home=home,
                        cdp_endpoint='ws+unix://' + str(sock) + ':/devtools/browser', node=pathlib.Path('/usr/bin/node'),
                        engine=ROOT / 'kit/browser/engine/engine.js', engine_modules=self.MODULES,
                        guide=ROOT / 'kit/browser/guide.md', relay_socket=self.work / 'relay.sock', connect_timeout_ms=20000,
                        display=':0', xauthority=self.work / 'none')
        vault, logs = FixtureVault(), []
        demo = vault.add('/web/demo/one/', [site.a], password=LIVE_PASSWORD, label='Demo')
        ctl = server.Controller(config, relay=FakeRelay(), broker=Broker(vault.call), log_fn=logs.append)
        task = asyncio.get_running_loop().create_task(ctl.run([], signals=False))
        ui = facade.UiFacade(ctl)

        async def until(cond, timeout=60.0):
            deadline = time.monotonic() + timeout
            while not cond():
                self.assertLess(time.monotonic(), deadline, 'timed out')
                await asyncio.sleep(0.05)

        async def cdp(target, method, params=None):
            return (await ctl.engine.call('cdp.send', {'target': target, 'method': method, 'params': params or {}},
                                          timeout=30))['result']

        async def evaluate(target, expression):
            return (await cdp(target, 'Runtime.evaluate', {'expression': expression, 'returnByValue': True}))['result'].get('value')

        try:
            await until(lambda: ctl.engine.state == 'connected', 90)
            target = (await cdp('browser', 'Target.createTarget', {'url': site.a + '/login'}))['targetId']
            await until(lambda: target in ctl.targets)
            for _ in range(200):
                look = await ui.fill_accounts(target)
                if look['accounts']:
                    break
                await asyncio.sleep(0.05)
            ctl.control.takeover('owner')
            await cdp(target, 'Page.bringToFront')
            hold = ('() => alert("CE test: a focus barrier")' if blocker == 'alert' else
                    '() => { const x = new XMLHttpRequest(); x.open("GET", "/hold", false); x.send(); }')
            await evaluate(target, 'document.querySelector("[name=password]").addEventListener("focus", ' + hold
                                   + ', {once: true}); 1')
            look = await ui.fill_accounts(target)
            proc, restarts = ctl.engine.proc, ctl.engine.restarts
            written = None

            async def password_written():
                return await evaluate(target, 'document.querySelector("[name=password]").value === '
                                      + json.dumps(LIVE_PASSWORD))
            with patch.object(fill, 'FILL_TIMEOUT', fill_timeout), patch.object(engine, 'BLOCKED_RETRY', 2):
                filling = asyncio.ensure_future(ui.fill_login(target, demo['id'], look['epoch'], look['document']))
                await until(lambda: target in ctl.dialogs if blocker == 'alert' else site.holding.is_set(), 30)
                try:
                    outcome = (await filling) and 'filled'
                except Refused as r:
                    outcome = r.code
                resumed = await ctl.resume('owner')
                held_engine_gone = proc.proc.returncode is not None
                if blocker == 'request':
                    site.release.set()                       # the page goes on: what the old engine held would follow
                    await until(lambda: ctl.engine.state == 'connected', 60)
                    await asyncio.sleep(1.0)
                    written = await password_written()
                elif ctl.engine.state == 'connected' and ctl.engine.proc is proc:
                    # The engine that held the fill is still there (no barrier): close the alert through it, as the
                    # person at the viewer would, and see whether the fill goes on.
                    await ctl.engine.call('page.handle_dialog', {'target_id': target, 'accept': True}, timeout=15)
                    await asyncio.sleep(1.0)
                    written = await password_written()
            seen = {'outcome': outcome, 'mode': resumed['mode'], 'held_engine_gone': held_engine_gone,
                    'restarts_before': restarts, 'restarts_after': ctl.engine.restarts, 'password_written': written}
            self.report['held_fill_' + blocker] = seen
            self.assertIsNot(written, True, 'nothing went in after Resume')
            self.assertEqual((outcome, resumed['mode']), ('unknown', 'agents'))
            self.assertTrue(held_engine_gone, 'the engine that held the fill had exited before agents got control')
            self.assertGreater(ctl.engine.restarts, restarts)
            if blocker == 'request':
                self.assertIs(written, False)
            for blob in (json.dumps(seen), '\n'.join(logs), json.dumps(ctl.status())):
                self.assertNotIn(LIVE_PASSWORD, blob)
        finally:
            site.release.set()
            ctl.stop()
            await asyncio.wait_for(task, 30)

    def test_the_owners_viewer_fill_and_resume_in_chromium(self):
        asyncio.run(self.drive_viewer())

    async def drive_viewer(self):
        """The owner's redesign, in Chromium through the real controller and engine: the viewer panel's fill (facade
        fill_tabs, fill_accounts, fill_login) puts the account's values into the tab's real login frame and nothing
        else; refusals for a changed document and another site's account; the owner submits; and Resume preserves a
        password the owner typed and one the panel filled into a cross-site frame."""
        site = Fixture()
        self.addCleanup(site.close)
        sock = self.work / 'cdp.sock'
        self.start_browser(sock)
        home = self.work / 'home'
        for sub in ('Downloads/om-browser', '.local/state'):
            (home / sub).mkdir(parents=True)
        config = Config(cert_window_reader=lambda: ([], 0.0), state=home / '.local/state/om-browser', downloads=home / 'Downloads/om-browser', home=home,
                        cdp_endpoint='ws+unix://' + str(sock) + ':/devtools/browser', node=pathlib.Path('/usr/bin/node'),
                        engine=ROOT / 'kit/browser/engine/engine.js', engine_modules=self.MODULES,
                        guide=ROOT / 'kit/browser/guide.md', relay_socket=self.work / 'relay.sock', connect_timeout_ms=20000,
                        display=':0', xauthority=self.work / 'none')
        vault, relay, logs = FixtureVault(), FakeRelay(), []
        a, b, a_local = site.a, site.b, site.a_local
        demo = vault.add('/web/demo/one/', [a], password=LIVE_PASSWORD, label='Demo')
        idp = vault.add('/web/idp/one/', [b], password=LIVE_IDP_PASSWORD, username='idp.user@example.test', label='IdP')
        framed = vault.add('/web/framed/one/', [a, a_local], password=LIVE_PASSWORD, label='Framed')
        typed_by_owner = 'Live-Owner-Typed-S3ntinel-5150'
        ctl = server.Controller(config, relay=relay, broker=Broker(vault.call), log_fn=logs.append)
        task = asyncio.get_running_loop().create_task(ctl.run([], signals=False))
        ui = facade.UiFacade(ctl)
        results = []

        async def until(cond, timeout=60.0):
            deadline = time.monotonic() + timeout
            while True:
                got = cond()
                if asyncio.iscoroutine(got):
                    got = await got
                if got:
                    return
                self.assertLess(time.monotonic(), deadline, 'timed out')
                await asyncio.sleep(0.1)

        async def connected():
            return ctl.engine.state == 'connected'

        async def cdp(target, method, params=None):
            got = await ctl.engine.call('cdp.send', {'target': target, 'method': method, 'params': params or {}}, timeout=30)
            return got['result']

        async def evaluate(target, expression):
            return (await cdp(target, 'Runtime.evaluate', {'expression': expression, 'returnByValue': True}))['result'].get('value')

        async def tab(path):
            target = (await cdp('browser', 'Target.createTarget', {'url': a + path}))['targetId']

            async def loaded():
                try:
                    f = await ctl.engine.call('page.login_fields', {'target_id': target}, timeout=20)
                except EngineError:
                    return False
                return f['signals'].get('ready') and bool(f['fields']) and target in {t['tab'] for t in await ui.fill_tabs()}
            await until(loaded, 30)
            return target

        async def refused(call):
            try:
                results.append(await call)
            except Exception as e:
                results.append({'refused': getattr(e, 'code', type(e).__name__)})
                return getattr(e, 'code', None)
            self.fail('not refused')

        async def typed(target):
            return (await ctl.engine.call('page.typed_password', {'target_id': target}, timeout=20))['typed']

        try:
            await until(connected, 90)
            seen = {}
            # 1. The owner looks at a login tab, takes control and fills it from the panel; the values are in the page's
            #    own fields, nothing is submitted.
            t1 = await tab('/login')
            ctl.control.takeover('owner')
            await cdp(t1, 'Page.bringToFront')
            look = await ui.fill_accounts(t1)
            results.append(look)
            self.assertEqual((look['origin'], look['login_origins']), (a, [a]))
            self.assertEqual({x['label'] for x in look['accounts']}, {'Demo', 'Framed'})
            done = await ui.fill_login(t1, demo['id'], look['epoch'], look['document'])
            results.append(done)
            self.assertEqual((done['filled'], done['submitted']), (['username', 'password'], False))
            self.assertIs(await evaluate(t1, 'document.querySelector("[name=username]").value === %s && '
                                             'document.querySelector("[name=password]").value === %s'
                                         % (json.dumps(USERNAME), json.dumps(LIVE_PASSWORD))), True)
            self.assertEqual(site.events, [], 'nothing was submitted')
            # The owner submits it: the site signs them in, and the tab leaves the login document.
            await evaluate(t1, 'document.querySelector("form").requestSubmit()')
            await until(lambda: 'login ok' in site.events, 30)
            seen['fill'] = {'filled': done['filled'], 'site': list(site.events)}

            # 2. Refusals: a document that changed since the look; an account of another site.
            t2 = await tab('/login')
            stale = await ui.fill_accounts(t2)
            await cdp(t2, 'Page.reload')

            async def reloaded():
                try:
                    return (await ui.fill_accounts(t2))['document'] != stale['document']
                except Exception:               # the page is still loading
                    return False
            await until(reloaded, 30)
            seen['document_changed'] = await refused(ui.fill_login(t2, demo['id'], stale['epoch'], stale['document']))
            fresh = await ui.fill_accounts(t2)
            seen['origin_mismatch'] = await refused(ui.fill_login(t2, idp['id'], fresh['epoch'], fresh['document']))
            self.assertEqual((seen['document_changed'], seen['origin_mismatch']), ('document_changed', 'origin_mismatch'))
            self.assertIs(await evaluate(t2, 'document.querySelector("[name=password]").value === ""'), True)

            # 3. A login form in a cross-site frame: the account that lists the frame's origin is filled into the frame.
            t3 = await tab('/framed')
            look = await ui.fill_accounts(t3)
            self.assertEqual((look['origin'], look['login_origins']), (a, [a_local]), 'the frame\'s origin, as CDP reads it')
            seen['frame_demo'] = await refused(ui.fill_login(t3, demo['id'], look['epoch'], look['document']))
            done = await ui.fill_login(t3, framed['id'], look['epoch'], look['document'])
            self.assertEqual(done['origin'], a_local)
            self.assertIs(await typed(t3), True, 'the frame holds the password')

            # 4. The owner types a password into t2 without submitting it; t4 is a page that puts one back.
            await cdp(t2, 'Page.bringToFront')
            await evaluate(t2, 'document.querySelector("[name=password]").focus()')
            await cdp(t2, 'Input.insertText', {'text': typed_by_owner})
            self.assertIs(await typed(t2), True)
            t4 = await tab('/sticky')
            await cdp(t4, 'Page.bringToFront')
            await evaluate(t4, 'document.querySelector("[name=password]").focus()')
            await cdp(t4, 'Input.insertText', {'text': typed_by_owner})

            # 5. Resume preserves the owner-typed and panel-filled fields.
            resumed = await ctl.resume('owner')
            self.assertEqual(resumed['mode'], 'agents')
            self.assertIs(await evaluate(t2, 'document.querySelector("[name=password]").value === ' + json.dumps(typed_by_owner)), True)
            self.assertIs(await typed(t2), True)
            self.assertIs(await typed(t3), True, 'the panel fill stays in its frame')
            self.assertIs(await typed(t4), True, 'the field with an input listener stays filled too')

            blobs = {'results': json.dumps(results, default=str), 'status': json.dumps(ctl.status()),
                     'logs': '\n'.join(logs), 'events': json.dumps(list(ctl.control.events.items)),
                     'vault': json.dumps(vault.calls)}
            for path in config.state.rglob('*'):
                if path.is_file():
                    blobs[str(path)] = path.read_text(errors='replace')
            for value in (LIVE_PASSWORD, LIVE_IDP_PASSWORD, typed_by_owner):
                for name, blob in blobs.items():
                    self.assertNotIn(value, blob, name)
            journal = [json.loads(line) for line in (config.state / 'journal.jsonl').read_text().splitlines()]
            seen['journal'] = [e['outcome'] for e in journal if e.get('op') == 'ui.fill']
            self.report.update({'engine': ctl.engine.status(), 'viewer': seen})
        finally:
            ctl.stop()
            await asyncio.wait_for(task, 30)


class SharedExistingPMTests(Case):
    """R8: two independent real controllers/broker admissions use one pre-existing synthetic local PM store.

    No store migration, import, credential write or Default proposal occurs during the tests. The production and
    development accounts are seeded once, before either workstation starts; all desktop/relay/engine I/O is fake.
    """

    def setUp(self):
        super().setUp()
        from test_pm_store import StoreCase, new_account
        from test_browser_controller import FakeDesktop
        self.store_case = StoreCase()
        self.store_case.setUp()
        self.addCleanup(self.store_case.doCleanups)
        self.enterContext(patch.object(server, 'Desktop', side_effect=lambda config: FakeDesktop()))
        self.existing = new_account(path='/web/existing/user1/', origins=(APP,), site=APP, username=USERNAME,
                                    passwords=(PASSWORD, SECOND))
        # A synthetic current Default that is deliberately not the first/oldest entry.
        self.existing['default'] = self.existing['history'][1]['id']
        self.store_case.seed(self.existing)
        self.dev_existing = new_account(path='/web/existing-dev/user1/', origins=(SOLO,), site=SOLO,
                                        passwords=(PASSWORD,), partition='dev')
        self.store_case.seed(self.dev_existing, partition='dev')
        # DO NOT MERGE (#512 proof Step 1): hold write.lock in pm.login_result's commit for 0.6 s (> 0.3 s StoreCase limit).
        import om_pm_store as pms
        real_sync = pms.Store._sync_folder
        self.enterContext(patch.object(pms.Store, '_sync_folder',
            lambda store: (time.sleep(0.6), real_sync(store))))
        self.requests = []
        # Serialize broker calls across worker threads (#512): StoreCase uses a 0.3 s lock limit (vs 20 s in
        # production) and patches s.protected_json / s.Client per call (not thread-safe), so a background
        # pm.login_result write overlapping the next workstation's guarded pm.fill can hit vault_busy or race mocks.
        self._store_lock = threading.RLock()
        raw_call = self.store_case.call
        def locked_call(*args, **kwargs):
            with self._store_lock:
                return raw_call(*args, **kwargs)
        self.store_case.call = locked_call

    @contextlib.asynccontextmanager
    async def workstations(self):
        worlds = []
        try:
            for label in ('main', 'second'):
                instance = instances.MAIN
                w = World({'T1': 'r8-login'})
                bound = dataclasses.replace(instance, runtime=w.d / 'runtime', api=w.d / 'api')
                w.config = dataclasses.replace(w.config, instance=bound,
                    state=w.home / '.local/state' / instance.unit_prefix,
                    downloads=w.home / 'Downloads' / instance.unit_prefix)
                w.config.downloads.mkdir(parents=True, exist_ok=True)
                w.site.pages = {
                    'r8-login': {'origin': APP, 'fields': [field(10, 'username'), field(11, 'password')],
                        'submit': lambda site, tab, node: correct(site, tab, node, want=SECOND, ok='r8-home')},
                    'r8-home': {'origin': APP, 'fields': [], 'signals': {'signed_in': True}},
                    'r8-failure': {'origin': APP, 'fields': [field(10, 'username'), field(11, 'password')], 'submit': 'error'},
                    'r8-code': {'origin': APP, 'fields': [field(62, 'code', max_length=7)],
                        'submit': lambda site, tab, node: 'r8-home' if CODE in tab.values.values() else 'error'},
                    'r8-human': {'origin': APP, 'fields': [], 'signals': {'passkey': True}},
                }
                mode = instance.controller_context
                cgroup = '0::/om.slice/' + instance.slice + '/' + instance.unit('-controller')
                peer = types.SimpleNamespace(kind=secrets_broker.BROKER,
                    initial={'mode': mode, 'cgroup': cgroup}, check=lambda: None)

                def call(request, peer=peer, name=label):
                    with self._store_lock:
                        self.requests.append((name, dict(request)))
                        return self.store_case.call('controller', request, peer_obj=peer)

                w.vault.call = call
                await w.start()
                worlds.append(w)
                await w.until(lambda: 'T1' in w.ctl.targets)
            yield worlds
        finally:
            for w in reversed(worlds):
                await w.stop()

    def assert_store_credentials_unchanged(self):
        got = self.store_case.account(self.existing['id'])
        self.assertEqual(got['default'], self.existing['default'])
        self.assertEqual([(e['id'], e['value']) for e in got['history']],
                         [(e['id'], e['value']) for e in self.existing['history']])
        self.assertFalse([r for _, r in self.requests if r['operation'] in
                         ('pm.write', 'pm.propose', 'pm.confirm', 'pm.import', 'pm.sync')])

    async def viewer_tree(self, w):
        """The real HTTP UI -> facade -> broker -> existing store, on a temporary Unix socket.

        Only the terminator's root uid and owner-device whois are injected. No installed file or network is read.
        """
        import om_browser_tls as tls
        from om_browser_ui import server as ui_server
        from test_browser_ui import SETTINGS, OWNER_NODE, PEER, request_bytes, read_response
        instance = instances.MAIN
        doc = dict(SETTINGS, port=443, names=[instance.private_name])
        host = instance.private_name
        app = ui_server.App(facade.UiFacade(w.ctl), doc, transport='proxy', instance=instance,
            downloads=w.config.downloads, local_addresses=lambda: [], whois=lambda client: dict(OWNER_NODE))
        path = str(w.d / 'fixture-ui.sock')
        prefix = tls.Proxy(socket.AF_INET, PEER, '100.64.0.10', 50000, 443).header(instance.private_name)
        async def call(data):
            reader, writer = await asyncio.open_unix_connection(path)
            try:
                writer.write(prefix + data)
                await writer.drain()
                return await asyncio.wait_for(read_response(reader), 5)
            finally:
                writer.close()
                await writer.wait_closed()
        with patch.object(ui_server, 'PEER_UID', os.getuid()):
            listener = await asyncio.start_unix_server(app.connection, path=path)
            async with listener:
                status, headers, body = await call(request_bytes('GET', '/', host=host,
                    login=None, forwarded_for=None, headers=[('Sec-Fetch-Site', 'none')]))
                self.assertEqual(status, 200)
                cookie = headers['set-cookie'][0].split(';')[0]
                csrf = re.search(rb'name="om-csrf" content="([^"]+)"', body).group(1).decode()
                status, _, body = await call(request_bytes('GET', '/api/pm/tree', host=host,
                    login=None, forwarded_for=None, cookie=cookie, csrf=csrf))
                self.assertEqual(status, 200)
                return json.loads(body)['tree']

    def test_both_viewers_list_existing_prod_entries_and_login_uses_current_default_in_its_own_engine(self):
        async def go():
            async with self.workstations() as worlds:
                lists = [await self.viewer_tree(w) for w in worlds]
                for tree in lists:
                    self.assertEqual([a['id'] for a in tree['accounts']], [self.existing['id']])
                    self.assertEqual(tree['accounts'][0]['default'], self.existing['default'])
                    self.assertNotIn(self.dev_existing['id'], json.dumps(tree))
                self.assertEqual(lists[0]['accounts'], lists[1]['accounts'])
                for w in worlds:
                    other = worlds[1] if w is worlds[0] else worlds[0]
                    other_fills = list(other.site.fills)
                    result = await w.login(w.session('orca_agent'), tab='T1', task_label='synthetic existing login')
                    self.assertEqual(result['outcome'], 'success', result)
                    self.assertEqual(result['entry'], {'id': self.existing['default'], 'default': True})
                    self.assertEqual(w.filled(), [('username', USERNAME), ('password', SECOND)])
                    self.assertEqual(other.site.fills, other_fills, 'a shared account never selects another engine')
                    self.assertFalse(w.relay.requests, 'ordinary current-Default use asks nobody')
                    w.nowhere(self, PASSWORD, SECOND)
                fills = [(name, r) for name, r in self.requests if r['operation'] == 'pm.fill']
                self.assertEqual({name for name, _ in fills}, {'main', 'second'})
                self.assertTrue(all(r['alias'] == PROD and r['origin'] == APP for _, r in fills))
                self.assert_store_credentials_unchanged()
        run(go())

    def test_owner_panel_fill_preserves_separate_epochs_and_refuses_the_other_views_stale_look(self):
        async def go():
            async with self.workstations() as (main, source):
                for w in (main, source):
                    w.ctl.control.takeover('owner_ui')
                source.ctl.control.advance('synthetic source epoch')
                source.site.tabs['T1'].n += 1
                main_ui, source_ui = facade.UiFacade(main.ctl), facade.UiFacade(source.ctl)
                look = await main_ui.fill_accounts('T1')
                with self.assertRaises(Refused) as error:
                    await source_ui.fill_login('T1', self.existing['id'], look['epoch'], look['document'])
                self.assertEqual(error.exception.code, 'control_changed')
                fresh = await source_ui.fill_accounts('T1')
                with self.assertRaises(Refused) as error:
                    await source_ui.fill_login('T1', self.existing['id'], fresh['epoch'], look['document'])
                self.assertEqual(error.exception.code, 'document_changed')
                self.assertEqual(main.filled() + source.filled(), [])
                result = await source_ui.fill_login('T1', self.existing['id'], fresh['epoch'], fresh['document'])
                self.assertEqual(source.filled(), [('username', USERNAME), ('password', SECOND)])
                self.assertEqual(main.filled(), [])
                self.assertNotIn(SECOND, json.dumps(result))
                before = main.ctl.control.epoch
                await source.ctl.resume('owner_ui')
                self.assertEqual(main.ctl.control.epoch, before)
                self.assertEqual(main.ctl.control.mode, 'owner')
                self.assert_store_credentials_unchanged()
        run(go())

    def test_failed_default_stops_after_one_submit_and_never_tries_an_alternate_on_either_instance(self):
        async def go():
            async with self.workstations() as worlds:
                for index, w in enumerate(worlds):
                    w.site.go(w.site.tabs['T1'], 'r8-failure')
                    if index:
                        refused = await w.login(w.session(), tab='T1', task_label='synthetic cross-instance refusal')
                        self.assertEqual((refused['outcome'], refused['signal']), ('refused', 'login_failed_before'))
                        self.assertTrue(all(kind == 'username' for kind, _ in w.filled()))
                        self.assertEqual(w.site.submits, [])
                        # The guard runs at the password boundary. Isolate this attempt from the authorized retry.
                        w.site.fills.clear()
                        w.site.go(w.site.tabs['T1'], 'r8-failure')
                        account = self.store_case.account(self.existing['id'])
                        entry = next(entry for entry in account['history'] if entry['id'] == account['default'])
                        retry = self.store_case.call('owner_ui', {
                            'operation': 'pm.write', 'alias': PROD, 'action': 'allow_retry', 'account': account['id'],
                            'entry': entry['id'], 'failed_at': entry['last_login']['at'],
                            'failure_id': entry['login_retry']['id'],
                        })
                        self.assertTrue(retry['changed'])
                    result = await w.login(w.session(), tab='T1', task_label='synthetic failed login')
                    self.assertEqual((result['outcome'], result['signal']), ('failure', 'error_shown'))
                    self.assertEqual(result['entry'], {'id': self.existing['default'], 'default': True})
                    self.assertEqual(w.filled(), [('username', USERNAME), ('password', SECOND)])
                    self.assertEqual(len(w.site.submits), 1)
                    self.assertFalse(w.relay.requests)
                    w.nowhere(self, PASSWORD, SECOND)
                    if index == 0:
                        await w.until(lambda: any(
                            entry['id'] == self.existing['default']
                            and (entry['last_login'] or {}).get('outcome') == 'failure'
                            for entry in self.store_case.account(self.existing['id'])['history']))
                        # StoreCase publishes the answer only after restoring its shared broker mocks.
                        await w.until(lambda: any(
                            answer['result'].get('recorded') is True and answer['result'].get('entry') == self.existing['default']
                            for answer in self.store_case.answers))
                self.assert_store_credentials_unchanged()
        run(go())

    def test_no_request_field_or_wrong_kernel_controller_binding_can_select_an_instance(self):
        async def go():
            async with self.workstations() as worlds:
                for w in worlds:
                    with self.assertRaises(Refused) as error:
                        await w.login(w.session(), tab='T1', task_label='synthetic refusal', instance='main')
                    self.assertEqual(error.exception.code, 'invalid')
                    self.assertFalse(w.site.fills)
                wrong = types.SimpleNamespace(kind=secrets_broker.BROKER, check=lambda: None,
                    initial={'mode': instances.MAIN.controller_context,
                             'cgroup': '0::/om.slice/om-browser.slice/om-browser.service'})
                request = {'operation': 'pm.fill', 'alias': PROD, 'account': self.existing['id'],
                           'field': 'PASSWORD', 'origin': APP, 'on_behalf': 'controller'}
                self.store_case.refused('controller', request, 'refused', peer_obj=wrong)
                good = types.SimpleNamespace(kind=secrets_broker.BROKER, check=lambda: None,
                    initial={'mode': instances.MAIN.controller_context,
                             'cgroup': '0::/om.slice/om-browser.slice/om-browser-controller.service'})
                self.store_case.refused('controller', dict(request, instance='main'), 'refused', peer_obj=good)
                self.assert_store_credentials_unchanged()
        run(go())

    def test_actual_code_waits_and_answers_stay_with_the_controller_that_asked(self):
        async def go():
            async with self.workstations() as worlds:
                tasks, waits = [], []
                for w in worlds:
                    w.site.go(w.site.tabs['T1'], 'r8-code')
                    tasks.append(w.start_login(w.session(), tab='T1', task_label='synthetic required code'))
                    waits.append((await w.pending('code'))[0])
                for index, w in enumerate(worlds):
                    with self.assertRaises(Refused):
                        await facade.UiFacade(w.ctl).submit_auth_input(waits[1 - index].request_id, CODE)
                    self.assertEqual(waits[index].state, 'pending')
                    self.assertFalse(w.site.fills)
                for w, wait in zip(worlds, waits):
                    await facade.UiFacade(w.ctl).submit_auth_input(wait.request_id, CODE)
                for w, task, wait in zip(worlds, tasks, waits):
                    self.assertEqual((await task)['outcome'], 'success')
                    self.assertEqual(w.filled(), [('code', CODE)])
                    self.assertEqual(wait.state, 'delivered')
                    with self.assertRaises(Refused):
                        await facade.UiFacade(w.ctl).submit_auth_input(wait.request_id, CODE)
                    w.nowhere(self, CODE, PASSWORD, SECOND)
        run(go())

    def test_a_required_human_step_keeps_the_existing_bound_prompt_and_another_instance_cannot_answer(self):
        async def go():
            async with self.workstations() as (main, source):
                source.site.go(source.site.tabs['T1'], 'r8-human')
                task = source.start_login(source.session(), tab='T1', task_label='synthetic human step')
                wait = (await source.pending('human'))[0]
                wrong = await main.ctl.auth.deliver({'v': 1, 'op': 'auth.deliver', 'kind': 'human',
                    'request_id': wait.request_id, 'decision': 'approve', 'update_id': 123})
                self.assertFalse(wrong['ok'])
                self.assertEqual(wait.state, 'pending')
                source.site.go(source.site.tabs['T1'], 'r8-home')
                self.assertTrue((await source.deliver('human', decision='approve', wait=wait))['ok'])
                self.assertEqual((await task)['outcome'], 'success')
                self.assertFalse(main.relay.requests)
                self.assertEqual(len(source.relay.asked('human')), 1)
                self.assert_store_credentials_unchanged()
        run(go())



# ======================================================================================================
# Which username field (#336)
# ======================================================================================================

def ufield(node, **attributes):
    """A username-kind field with the attributes a real page gives it (name, id, autocomplete, type)."""
    return field(node, 'username', attributes=attributes)


#: A whole-page form (ASP.NET WebForms style): a header search box, the login username, the password, a footer newsletter.
WHOLE_PAGE = [ufield(200, name='q'), ufield(201, name='LoginUserName', id='ctl00_LoginUserName'), field(202, 'password'),
              ufield(203, type='email', name='NewsletterEmail', placeholder='you@yours.com')]


def nodes(w, tab='T1'):
    """(filled nodes, submitted nodes) of a tab."""
    return ([f[2] for f in w.site.fills if f[0] == tab], [s[2] for s in w.site.submits if s[0] == tab])


class UsernameChoiceTests(Case):
    """#336: the username is the one closest BEFORE the password in its form, by attribute class first (autocomplete
    username/email, then a name or id hint, then anything else); 2 or more in the best class refuse ambiguous_username
    with nothing filled; Enter only ever goes into the chosen field; after the login's own first submit a lone
    username-kind field is a login step only with autocomplete=username."""

    def run_on(self, pages, body, tab_page):
        with patch.dict(PAGES, pages):
            self.world(body, tabs={'T1': tab_page})

    def test_a_plain_single_username_and_password_form_still_signs_in(self):
        async def body(w):
            r = await w.login(w.session('owner'), account=w.acct['id'], tab='T1', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('success', 'signed_in'))
            self.assertEqual(nodes(w), ([10, 11], [11]))
        self.world(body, tabs={'T1': 'login'})

    def test_a_whole_page_form_picks_the_login_username_and_never_touches_search_or_newsletter(self):
        for form in (0, None):              # one whole-page form, and fields outside any form (they share one key)
            with self.subTest(form=form):
                fields = [dict(f, form=form) for f in WHOLE_PAGE]

                async def body(w):
                    r = await w.login(w.session('owner'), account=w.acct['id'], tab='T1', task_label='t')
                    self.assertEqual((r['outcome'], r['signal']), ('success', 'signed_in'))
                    filled, submitted = nodes(w)
                    self.assertEqual(filled, [201, 202], 'the login username and the password only')
                    self.assertEqual(submitted, [202], 'Enter only in the password field')
                    self.assertEqual(w.filled(), [('username', USERNAME), ('password', PASSWORD)])
                self.run_on({'nc-login': {'origin': A, 'fields': fields, 'submit': correct}}, body, 'nc-login')

    def test_autocomplete_username_wins_over_a_closer_hinted_field(self):
        async def body(w):
            r = await w.login(w.session('owner'), account=w.acct['id'], tab='T1', task_label='t')
            self.assertEqual(r['outcome'], 'success')
            self.assertEqual(nodes(w), ([211, 212], [212]))
        self.run_on({'ac-login': {'origin': A, 'fields': [ufield(211, autocomplete='username'), ufield(210, name='email'),
                                                          field(212, 'password')], 'submit': correct}}, body, 'ac-login')

    def test_two_equally_ranked_fields_before_the_password_refuse_with_nothing_filled(self):
        async def body(w):
            r = await w.login(w.session('owner'), account=w.acct['id'], tab='T1', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('refused', 'ambiguous_username'))
            self.assertEqual(nodes(w), ([], []))
            self.assertEqual([c for c in w.vault.calls if c['operation'] == 'pm.fill'], [], 'the vault was not asked')
        self.run_on({'two-email': {'origin': A, 'fields': [ufield(220, name='email'), ufield(221, name='login_email'),
                                                           field(222, 'password')], 'submit': correct}},
                    body, 'two-email')

    def test_a_following_field_is_used_only_when_none_precedes(self):
        async def body(w):
            r = await w.login(w.session('owner'), account=w.acct['id'], tab='T1', task_label='t')
            self.assertEqual(r['outcome'], 'success')
            self.assertEqual(nodes(w), ([231, 230], [230]))
        self.run_on({'after': {'origin': A, 'fields': [field(230, 'password'), ufield(231, name='user')],
                               'submit': correct}}, body, 'after')

    def test_post_2fa_dashboard_with_an_email_field_fills_nothing_and_succeeds(self):
        async def body(w):
            w.vault.totp_codes = ['246810']
            r = await w.login(w.session('owner'), account=w.totp['id'], tab='T1', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('success', 'left_login'))
            filled, submitted = nodes(w)
            self.assertNotIn(83, filled, 'the dashboard newsletter box gets no fill')
            self.assertNotIn(83, submitted, 'and no Enter')
            self.assertEqual(filled, [80, 81, 82])
        self.run_on({'totp-home': {'origin': T, 'fields': [ufield(83, autocomplete='email', type='email',
                                                                    name='newsletter')], 'submit': 'totp-home'}},
                    body, 'totp-login')

    def test_after_a_submit_a_username_step_needs_autocomplete_username(self):
        async def body(w):
            r = await w.login(w.session('owner'), account=w.acct['id'], tab='T1', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('success', 'signed_in'))
            self.assertEqual(nodes(w), ([240, 241, 242], [241, 242]))
        self.run_on({'cont-a': {'origin': A, 'fields': [ufield(240), field(241, 'password')], 'submit': 'cont-b'},
                     'cont-b': {'origin': A, 'fields': [ufield(242, autocomplete='username')], 'submit': 'home'}},
                    body, 'cont-a')

    def test_the_first_username_step_uses_the_choice_rule_and_refuses_a_tie(self):
        async def body(w):
            r = await w.login(w.session('owner'), account=w.acct['id'], tab='T1', task_label='t')
            self.assertEqual(r['outcome'], 'success')
            self.assertEqual(nodes(w)[1][0], 251, 'Enter in the chosen username field')
            self.assertEqual(nodes(w)[0][0], 251)
            w.site.tabs['T2'] = Tab('T2', 'first-tie')
            r = await w.login(w.session('owner'), account=w.acct['id'], tab='T2', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('refused', 'ambiguous_username'))
            self.assertEqual(nodes(w, 'T2'), ([], []))
        self.run_on({'first-pick': {'origin': A, 'fields': [ufield(250), ufield(251, name='username'),
                                                            ufield(252, type='email', placeholder='newsletter')],
                                    'submit': 'pass-step'},
                     'first-tie': {'origin': A, 'fields': [ufield(253, name='user', form=0),
                                                           dict(ufield(254, name='email'), form=1)],
                                   'submit': 'pass-step'}}, body, 'first-pick')


class TwoStepVerdictTests(Case):
    """Controller guards, also green before #455: one attempt across steps, genuine rejections stop it.

    The defect's default-gate regression is describe.test.js; TwoStepAnnouncementTests runs the real local engine.
    """

    def test_a_delayed_password_step_fills_the_default_without_a_question(self):
        async def body(w):
            [default] = w.vault.entries('/web/example/demo/')
            result = await w.login(w.session('orca_agent'), account=w.acct['id'], tab='T1', task_label='two steps')
            self.assertEqual((result['outcome'], result['entry']), ('success', {'id': default, 'default': True}))
            self.assertEqual([x['step'] for x in result['steps']], ['username', 'submit', 'password', 'submit'])
            self.assertEqual(w.filled(), [('username', USERNAME), ('password', PASSWORD)])
            self.assertEqual(w.relay.asked(), [])
        with patch.dict(PAGES, {'two-step-user': dict(PAGES['user-step'], delay=0.02)}):
            self.world(body, tabs={'T1': 'two-step-user'})

    def test_a_wrong_username_is_not_followed_by_a_password_fill(self):
        async def body(w):
            result = await w.login(w.session('orca_agent'), account=w.acct['id'], tab='T1', task_label='two steps')
            self.assertEqual((result['outcome'], result['signal'], result['entry']), ('failure', 'error_shown', None))
            self.assertEqual(w.filled(), [('username', USERNAME)])
            self.assertEqual([c['field'] for c in w.vault.calls if c['operation'] == 'pm.fill'], ['USERNAME'])
        with patch.dict(PAGES, {'two-step-invalid': dict(PAGES['user-step'], submit='error')}):
            self.world(body, tabs={'T1': 'two-step-invalid'})


@requires_live
class TwoStepAnnouncementTests(unittest.TestCase):
    """Local Chromium and fixture credentials only; no installed browser, real account, vault or Telegram."""

    CHROMIUM = LiveLoginTests.CHROMIUM
    setUp = LiveLoginTests.setUp
    tearDown = LiveLoginTests.tearDown
    spawn = LiveLoginTests.spawn
    display = LiveLoginTests.display
    start_browser = LiveLoginTests.start_browser

    def test_logins_against_fixture_sites(self):
        asyncio.run(self.two_steps())

    async def two_steps(self):
        class TwoPageFixture(Fixture):
            def get(self, h):
                if h.path.startswith('/two-step'):
                    invalid = '?' in h.path
                    # Google's same-document transition: password appears and an assertive live region says Welcome.
                    script = ('<script>f.addEventListener("submit", e => {'
                              'if (document.getElementById("pw")) return; e.preventDefault();'
                              + ('u.setAttribute("aria-invalid", "true"); '
                                 'notice.textContent = "Couldn\'t find your Google Account";'
                                 + ('f.insertAdjacentHTML("beforeend", \'<input type=password>\');'
                                    if h.path.endswith('with-password') else '')
                                 if invalid else
                                 'const user = u.value; f.action = "/pass-step"; '
                                 'f.innerHTML = \'<input type=hidden name=username><input id=pw name=password '
                                 'type=password autocomplete=current-password><button>Next</button>\'; '
                                 'f.elements.username.value = user; notice.textContent = "Welcome";')
                              + '});</script>')
                    return h.send(200, _html('two steps', '<form id=f method=post><input id=u name=username '
                                            'type=email autocomplete=username><button>Next</button></form>'
                                            '<div id=notice aria-live=assertive></div>' + script))
                return super().get(h)

        site = TwoPageFixture()
        self.addCleanup(site.close)
        sock = self.work / 'cdp.sock'
        self.start_browser(sock)
        home = self.work / 'home'
        downloads = home / 'Downloads/om-browser'
        downloads.mkdir(parents=True)
        config = Config(cert_window_reader=lambda: ([], 0.0), state=home / '.local/state/om-browser',
                        downloads=downloads, home=home, cdp_endpoint='ws+unix://' + str(sock) + ':/devtools/browser',
                        node=pathlib.Path('/usr/bin/node'), engine=ROOT / 'kit/browser/engine/engine.js',
                        engine_modules=self.MODULES, guide=ROOT / 'kit/browser/guide.md',
                        relay_socket=self.work / 'relay.sock', connect_timeout_ms=20000)
        vault, relay = FakeVault(), FakeRelay()
        account = vault.add('/web/two-step/demo/', [site.a], password=LIVE_PASSWORD)
        [default] = vault.entries('/web/two-step/demo/')
        ctl = server.Controller(config, relay=relay, broker=Broker(vault.call), desktop=FakeDesktop(), log_fn=lambda _: None)
        task = asyncio.create_task(ctl.run([], signals=False))
        try:
            async with asyncio.timeout(90):
                while ctl.engine.state != 'connected':
                    await asyncio.sleep(0.1)
            for suffix, expected in (('', 'success'), ('?invalid', 'failure'), ('?invalid-with-password', 'failure')):
                opened = await ctl.engine.call('cdp.send', {'target': 'browser', 'method': 'Target.createTarget',
                                                          'params': {'url': site.a + '/two-step' + suffix}})
                target = opened['result']['targetId']
                async with asyncio.timeout(30):
                    while True:
                        fields = await ctl.engine.call('page.login_fields', {'target_id': target})
                        if fields['origin'] == site.a and fields['signals']['ready'] and fields['fields']:
                            break
                        await asyncio.sleep(0.1)
                session = Session('two-step' + suffix, P('orca_agent'))
                ctl.sessions[session.id] = session
                result = await ctl.logins.tool(session, {'tab': target, 'account': account['id'],
                                                        'task_label': 'two-step fixture', 'wait_s': 50})
                self.assertEqual(result['outcome'], expected, result)
                self.assertEqual(result['entry'], {'id': default, 'default': True} if expected == 'success' else None)
                self.assertEqual([s['step'] for s in result['steps']],
                                 ['username', 'submit', 'password', 'submit'] if expected == 'success'
                                 else ['username', 'submit'])
                if expected == 'failure':
                    self.assertEqual(result['signal'], 'error_shown', result)
            self.assertEqual(relay.asked(), [])
            self.assertEqual(site.events, ['steps ok'], 'only the accepted username reached a password submit')
        finally:
            ctl.stop()
            await task
            await asyncio.gather(*ctl._tasks, return_exceptions=True)


if __name__ == '__main__':
    unittest.main()
