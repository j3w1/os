"""tools/call: every agent tool call passes here. Engine tools are checked against the policy, the
control rules and the principal's folders, then forwarded to the agent's engine MCP session; CE tools
are answered by the controller. Every call is journaled (never its arguments)."""
from __future__ import annotations

import asyncio
import base64
import json
import pathlib
import re
import time

import ce_browser_instances as instances
from ce_core import VIEWER_NAME

from . import files, policy
from .control import Refused, iso, plain_label
from .engine import EngineError, EngineUnavailable
from .journal import origin_of
from .mcp import McpError, text_result
from .peers import AGENTS
from .phone import FIELDS, FOLD, phone_adb_detail

CDP_METHOD = re.compile(r'[A-Z][A-Za-z]+\.[a-z][A-Za-z]*\Z')
PRIVATE_SITE = (f'Owner-only pages on {VIEWER_NAME} refuse agents with 403. '
                'That is a stop: report it, and do not look for another way in.')
PRIVATE_SITE_REDIRECT = 'Chromium did not name the blocked destination. ' + PRIVATE_SITE
MANAGED_NAVIGATION_BLOCK = 'net::ERR_BLOCKED_BY_ADMINISTRATOR'
PLAYWRIGHT_MANAGED_BLOCK = re.compile(r'^### Error\nError: [\w.]+: ' + re.escape(MANAGED_NAVIGATION_BLOCK) + r'\b')
#: The answer every tool but the one that handles it gets while a dialog or a file chooser is open (a modal state):
#: Playwright MCP's fixed error first, then the modal state. Page content never comes before the error section, so a
#: page cannot write this answer; a modal state's description (a dialog's message) is the page's, so only its line's
#: end names the tool.
MODAL_SHOWN = re.compile(r'### Error\nError: Tool "[a-z_]+" does not handle the modal state\.\n'
                         r'(?:.*\n)*?### Modal state\n((?:- \[.*\]: can be handled by [a-z_]+\n?)+)')
#: The modal states a look counts for: the view the tool that handles each needs (policy.ENGINE_TOOLS).
MODAL_VIEWS = {'browser_handle_dialog': 'dialog', 'browser_file_upload': 'chooser'}
UNKNOWN = ('The result of this call was lost ({why}). It may or may not have happened: look at the page again '
           '(browser_snapshot) before you retry anything.')


class Unknown(Exception):
    """An input call that was sent but whose result was lost."""


async def call(ctl, conn, params: dict, ident) -> dict:
    result = await _call(ctl, conn, params, ident)
    if params.get('name') == 'browser_phone':
        return result
    notices = ctl.control.holder_notices(conn.session)
    if notices:
        result = dict(result, content=[*result.get('content', []), *notices])
    return result


async def _call(ctl, conn, params: dict, ident) -> dict:
    session = conn.session
    name = params.get('name')
    args = params.get('arguments') or {}
    if not isinstance(name, str) or not isinstance(args, dict):
        raise McpError(-32602, 'Invalid params')
    # The epoch this call arrived in: input that waits (staging, opening a session, the queue) while it changes is
    # dropped. An idle lease that expired is expired first, so the first input after it is not "dropped".
    ctl.control.tick()
    arrival = ctl.control.epoch
    record = {'principal': session.principal.kind, 'session': session.id, 'tool': name[:80],
              'origin': origin_of(args.get('url')), 'epoch': arrival}
    try:
        try:
            conn.peer.check()
        except Exception:
            raise Refused('peer_changed', 'This connection\'s process exited or changed context.') from None
        if name != 'browser_phone':
            ctl.control.refresh_waiter(session)
        if session.principal.kind not in AGENTS:
            raise Refused('not_allowed', 'This context does not drive the browser.')
        scope_error = policy.scope_refusal(session.scope, name, args, session.tools)
        if scope_error is not None:
            raise Refused('scope_refused', scope_error)
        if name not in policy.ALWAYS and name != 'browser_phone':
            ctl.certs.take_notice(session)       # a tab the certificate guard closed while this agent held the lease
        if name == 'browser_phone':
            result = await phone_tool(ctl, session, args, record)
        elif name in policy.CE_TOOL_NAMES:
            result = await ce_tool(ctl, conn, name, args, ident)
        elif name in policy.ENGINE_TOOLS:
            result = await engine_tool(ctl, conn, name, args, ident, arrival)
        else:
            raise Refused('not_allowed', name + ' is not offered by OM Browser'
                          + (' (' + policy.EXCLUDED[name] + ')' if name in policy.EXCLUDED else '') + '.')
    except Refused as r:
        if name != 'browser_phone' and r.code in ('lease_held', 'credential_flow') and ctl.control.lease is not None \
                and ctl.control.lease.session is not session:
            details = ctl.control.join(session, session.purpose or name)
            r.details.update(details)
            if r.code == 'lease_held':
                r = ctl.control._held(session)
        ctl.journal(**record, outcome='refused:' + r.code)
        return text_result(r.payload(), error=True)
    except Unknown as u:
        ctl.journal(**record, outcome='unknown', detail=str(u))
        return text_result({'outcome': 'unknown', 'message': UNKNOWN.format(why=str(u))}, error=True)
    except McpError:
        ctl.journal(**record, outcome='failed:protocol')
        raise
    except Exception as e:      # a bug or an unforeseen input: answered and journaled, never a silent hang
        ctl.log('<3>ce-browser-controller: ' + name[:80] + ' failed: ' + type(e).__name__)
        detail = type(e).__name__
        failure = getattr(e, 'connect_failure', None) if name == 'browser_phone' else None
        if failure is not None:
            detail += ' ' + phone_adb_detail(failure, 'connect')
        ctl.journal(**record, outcome='failed:internal', detail=detail)
        raise McpError(-32603, 'Internal error (' + type(e).__name__ + '); nothing more is known about its effect.') from None
    ctl.journal(**record, outcome='failed' if result.get('isError') else 'ok')
    return result


# ---------- engine tools ----------

async def engine_tool(ctl, conn, name: str, args: dict, ident, arrival: int) -> dict:
    session, engine = conn.session, ctl.engine
    view_generation = session.view_generation
    tool = policy.ENGINE_TOOLS[name]
    kind, view = policy.classify(name, args)
    mutating = kind == policy.INPUT
    own = own_extensions(ctl, session)
    if session.principal.kind != 'owner':
        if (name == 'browser_navigate' or (name == 'browser_tabs' and args.get('action') == 'new')) \
                and policy.names_private_site(args):
            raise Refused('private_site', PRIVATE_SITE)
        args = files.check_file_urls(ctl.config, args)
    code = policy.engine_refusal(session.principal.kind, args, own)
    if code == 'javascript_url':
        raise Refused('javascript_url', 'Agents never open javascript: URLs: the browser runs one in the page the tab '
                      'shows. Run code with browser_evaluate.')
    if code == 'privileged_page':
        raise Refused('privileged_page', PRIVILEGED)
    if session.principal.kind != 'owner' and name in policy.WHILE_RESERVED and policy.names_extension_page(args):
        # Extension navigation is input; Stop also blocks its page reads.
        ctl.control.check(session, mutating=False, reads_page=True)
    if name in policy.RUNS_CODE and session.principal.kind != 'owner' and not ctl.targets_known:
        raise Refused('engine_unavailable', 'The browser\'s tabs are being read after the engine (re)connected; try again '
                      'shortly.')
    if code or (name in policy.RUNS_CODE and session.principal.kind != 'owner' and _reserved_open(ctl, own)):
        raise Refused('extension_reserved', 'The OS Password Manager extension\'s pages, the browser\'s own pages and '
                      'other extensions\' pages are not agents\': agents do not open them, and run no code in any page '
                      'while one is open.')
    if name in policy.CERT_BACKSTOP:
        certificate_backstop(ctl, session)
    if session.principal.kind != 'owner' and name not in policy.WHILE_RESERVED:
        # Reached without naming it (another tab, the history, an extension's tabs.create): the session's tab may be it.
        # Playwright lists no DevTools window as a tab, so one open is no such tab.
        if not ctl.targets_known:
            raise Refused('engine_unavailable', 'The browser\'s tabs are being read after the engine (re)connected; try '
                          'again shortly.')
        if _reserved_open(ctl, own, tabs=True):
            raise Refused('privileged_page_open', 'A tab shows one of the browser\'s own pages, an OS page or another '
                          'extension\'s page. Agents only switch, close or navigate tabs while one is open (browser_tabs, '
                          'browser_navigate): leave it or close it.',
                          targets=sorted(t for t, v in ctl.targets.items() if _reserved(v, own, tabs=True)))
    if engine.state != 'connected':
        raise Refused('engine_unavailable', 'The browser engine is ' + engine.state + (': ' + engine.detail if engine.detail else '')
                      + '. browser_status says more.', blocking_pages=engine.blocked or None)
    # Who may act at all comes first (mode, flow, lease); then whose tab; then how fresh the view is.
    periods = ctl.control.stop_periods
    ctl.control.check(session, mutating=mutating, reads_page=tool.reads_page)
    try:
        await conn.engine.ensure()          # a (re)opened session resets the tab choice and the view
    except (EngineUnavailable, EngineError, TimeoutError, McpError):
        raise Refused('engine_unavailable', 'The browser engine could not open a session for you; try again shortly.')
    # Input drives the session's own tab: it must have opened one or chosen the one the owner pointed it at.
    if mutating and name != 'browser_tabs' and session.tab_generation != engine.generation:
        raise Refused('own_tab_first', 'Open your own tab first (browser_tabs {"action": "new"}), or select the tab the '
                      'owner pointed you at (browser_tabs {"action": "select"}): the owner\'s tabs are not yours.')
    ctl.control.check(session, mutating=mutating, view=view, reads_page=tool.reads_page)
    staged = []
    try:
        if tool.upload and args.get('paths') is not None:
            paths = await asyncio.to_thread(files.stage_uploads, ctl.config, session.principal.kind, conn.engine.staging,
                                            args['paths'])
            args = dict(args, paths=paths)
            staged = paths
        if session.principal.kind != 'owner' and any(policy.file_url(v) for v in policy._strings(args)):
            args = await asyncio.to_thread(files.stage_file_urls, ctl.config, conn.engine.staging, args, staged=staged)
    except Refused:
        for batch in {pathlib.Path(p).parents[1] for p in staged}:
            files.clear_staging(batch)
        raise
    export_session = None
    export_request = next(conn.engine.ids) if name == 'browser_storage_state' else None

    async def send():
        nonlocal export_session
        if name in policy.CERT_BACKSTOP:
            certificate_backstop(ctl, session)
        epoch = ctl.control.epoch
        conn.mark_sent(ident)
        try:
            if export_request is not None:
                export_session = conn.engine.name
            response = await conn.engine.request('tools/call', {'name': name, 'arguments': args},
                                                 timeout=ctl.config.tool_timeout,
                                                 **({'ident': export_request} if export_request is not None else {}))
        except EngineUnavailable as e:
            if not e.sent:
                raise Refused('engine_unavailable', 'The browser engine is not connected; nothing was sent.') from None
            raise Unknown('the browser engine restarted while it ran') from None
        except TimeoutError:
            if mutating:
                # A hung input call would hold the queue: the engine restarts, which also ends the call.
                engine.restart(name + ' did not answer in ' + str(int(ctl.config.tool_timeout)) + ' s')
            raise Unknown('it did not answer in ' + str(int(ctl.config.tool_timeout)) + ' s') from None
        except EngineError as e:
            if e.reason in ('unknown_session', 'session_closed'):
                raise Unknown('the engine session ended') from None
            raise Refused('engine_refused', 'The engine refused: ' + e.reason + '.') from None
        return response, epoch

    try:
        if mutating:
            response, epoch = await ctl.control.run_input(session, name, send, view=view, reads_page=tool.reads_page,
                                                          arrival=arrival)
        else:
            response, epoch = await send()
    except Unknown:
        session.page_epoch = session.dialog_epoch = session.chooser_epoch = None
        raise
    except Refused:
        for batch in {pathlib.Path(p).parents[1] for p in staged}:
            files.clear_staging(batch)  # earlier calls' copies may still be in a page
        raise
    if not isinstance(response, dict):
        raise Unknown('the engine gave no answer')
    if 'error' in response:
        err = response['error'] if isinstance(response['error'], dict) else {}
        raise McpError(err.get('code', -32603), str(err.get('message', 'error'))[:500], err.get('data'))
    result = response.get('result')
    if not isinstance(result, dict):
        raise Unknown('the engine gave no answer')
    failed = bool(result.get('isError'))
    if name == 'browser_tabs' and args.get('action') in ('new', 'select') and not failed:
        session.tab_generation = engine.generation
    if tool.reads_page and ctl.control.stop_periods != periods:
        if name == 'browser_storage_state' and export_session:
            try:
                await ctl.engine.call('mcp.clear_exports', {'session': export_session, 'request_id': export_request}, timeout=10)
            except (EngineError, EngineUnavailable, TimeoutError):
                pass
        return {'content': [{'type': 'text', 'text': json.dumps({'done': not failed, 'note': STOP_SPANNED})}],
                'isError': failed}
    if not failed and (tool.observes or _shows_refs(result)):
        ctl.control.observed(session, 'page', epoch, view_generation)
    elif failed:
        for what in _shows_modal(result):
            ctl.control.observed(session, what, epoch, view_generation)  # enough for that dialog or chooser only
        # Chromium can block a later redirect without returning its destination to Playwright.
        # Keep the original error, as other managed navigation blocks can share this code.
        if session.principal.kind != 'owner' and any(
                item.get('type') == 'text' and PLAYWRIGHT_MANAGED_BLOCK.match(item.get('text', ''))
                for item in result.get('content', ())):
            result = dict(result, content=[*result['content'], {'type': 'text', 'text': PRIVATE_SITE_REDIRECT}])
    if ctl.control.epoch != epoch:
        result = dict(result, content=list(result.get('content') or []) + [{
            'type': 'text', 'text': 'Note: the control epoch changed while this call ran (' + ctl.control.epoch_reason
                                    + '): look at the page again before acting on it.'}])
    return result


def _shows_refs(result: dict) -> bool:
    return any(isinstance(c, dict) and c.get('type') == 'text' and '[ref=' in str(c.get('text'))
               for c in result.get('content') or [])


def _shows_modal(result: dict) -> set:
    """While a dialog or a file chooser is open every tool but the one that handles it fails, browser_snapshot included,
    and its answer shows the modal state: that is the look the handling tool needs (and only it). The views ('dialog',
    'chooser') such an answer is a look for."""
    content = result.get('content') or []
    if not (content and isinstance(content[0], dict) and content[0].get('type') == 'text'):
        return set()
    found = MODAL_SHOWN.match(str(content[0].get('text')))
    if not found:
        return set()
    return {MODAL_VIEWS[tool] for tool in re.findall(r'can be handled by ([a-z_]+)$', found.group(1), re.M)
            if tool in MODAL_VIEWS}


#: Stop also suppresses reads already in progress, including when Resume arrives before their answer.
STOP_SPANNED = 'Page content withheld: the owner stopped agents while this call ran. Observe again after Resume.'
#: The backstop while a tab shows a certificate warning (PES #149 R12 c).
CERT_INTERSTITIAL = ('A certificate warning, policy window, broker reconciliation or reconnect check is pending. '
                     'Agents never click or type through a warning: OS refuses tools that act on a page as it is '
                     '(and desktop input) until policy is safely closed, pending writes are fenced and the reload '
                     'margin has passed. Look at it, leave or close the tab (browser_tabs, browser_navigate), or, '
                     'for a private (LAN) host the owner wants, accept its certificate with browser_cert_accept. '
                     'Never for a public host. See browser_status.certificates (also included here) for '
                     'scanning/scan_exhausted, recovering, recovery_state, window_active, unresolved_open, '
                     'fence_ready, fence_error and hold_remaining_s. An exhausted scan needs a new engine '
                     'connection; unknown policy state needs a safe closed file. A successful close retires its '
                     'permit. An unknown or interrupted close/reset has no timed escape: broker reconciliation '
                     'must succeed. A new engine connection or a later certificate flow can retry reconciliation; '
                     'unresolved_open_remaining_s is null until it succeeds. For fence_error: busy means a lock '
                     'wait, unavailable means broker/policy I/O, unknown_outcome means no definite acknowledgement, '
                     'and refused needs administrator review of caller/state validation.')
#: The refusal of a browser page or another extension's page.
PRIVILEGED = ('Agents do not open the browser\'s own pages (chrome:, chrome-untrusted:, devtools:) or the pages of an '
              'extension their principal did not load (chrome-extension:): chrome://extensions drives every extension, '
              'the OS Password Manager included.')


def own_extensions(ctl, session) -> frozenset:
    """The extensions this session's principal loaded (browser_extension load): their pages are its to open."""
    return ctl.extensions.ids_of(session.principal.kind)


def _reserved(target: dict, own, tabs: bool = False) -> bool:
    """Whether a tracked page is a CE page, a browser page or another extension's page (with tabs, one Playwright lists
    as a tab: not a DevTools window)."""
    return (bool(target.get('reserved')) and not (tabs and target.get('devtools'))) \
        or (target.get('extension') is not None and target['extension'] not in own)


def _reserved_open(ctl, own, tabs: bool = False) -> bool:
    """Whether a tab shows a CE page, a browser page or another extension's page, where no agent runs code."""
    return any(_reserved(t, own, tabs) for t in ctl.targets.values())


def _marking(sent, fn):
    """fn as run_input runs it: the call counts as sent (it is no longer cancelled) only once it really runs, so a
    call still queued behind the input lock goes with its connection."""
    async def run():
        sent()
        return await fn()
    return run


# ---------- CE tools ----------

def app_phone_target(ctl, args):
    if (args.get('action') not in ('connect', 'status') or 'package' not in args
            or ctl.phone_routes is None):
        return None
    if (set(args) - {'action', 'package', 'phone', 'route'}
            or any(not isinstance(args[field], str) for field in ('phone', 'route') if field in args)):
        raise Refused('invalid', 'Use the exact package and any explicit phone or route.')
    routes, package = ctl.phone_routes, args['package']
    phone, route = routes.resolve(package, phone=args.get('phone'), route=args.get('route'))
    selection = routes.selection(package, args.get('phone'), args.get('route'))
    scope = (selection, routes.version(selection)) if selection is not None else None
    return phone, route, scope


async def phone_tool(ctl, session, args, record):
    if ctl.config.instance != instances.MAIN:
        raise Refused('invalid', 'Use OM Browser for the phone.')
    action = args.get('action')
    if action in ('list', 'status') and set(args) == {'action'}:
        return text_result({'phones': [phone.describe() for phone in ctl.phones.values()]})
    target = app_phone_target(ctl, args)
    phone_name = target[0] if target is not None else args.get('phone')
    phone = ctl.phones.get(phone_name) if isinstance(phone_name, str) else None
    if phone is not None:
        record['epoch'] = phone.control.epoch
    if target is not None:
        package, (_, route, scope) = args['package'], target
        available = phone is not None and route in phone.routes()
        if action == 'status':
            return text_result({'package': package, 'phone': phone_name, 'route': route, 'available': available})
        if not available:
            raise Refused('phone_unavailable', 'The selected app route is unavailable.', phone=phone_name, route=route)
    if phone is not None:
        try:
            if target is not None:
                result = await phone.tool(session, {'action': action, 'phone': phone_name, 'route': route},
                                          package=package, routes=ctl.phone_routes, route_scope=scope)
            else:
                route = args.get('route')
                result = await phone.tool(session, args)
            if phone_name == FOLD and action == 'connect' and route != 'vnc':
                failure = getattr(phone.adb, 'connect_failure', None)
                if failure is not None and (result.get('isError') or failure.details.get('phase') == 'switch_to_5555'):
                    record['detail'] = phone_adb_detail(failure, 'connect')
            return result
        except Refused as error:
            if phone_name == FOLD and (action == 'ui_text' or error.code == 'phone_adb'
                                       or getattr(error, 'connect_failure', None) is not None
                                       or error.details.get('reason') == 'display_changed'):
                phase = action if isinstance(action, str) and action in FIELDS else 'request'
                record['detail'] = phone_adb_detail(error, phase)
            raise
    raise Refused('phone_unavailable', 'Choose an available phone from list.')


async def ce_tool(ctl, conn, name: str, args: dict, ident) -> dict:
    session = conn.session
    if session.principal.kind == 'hermes' and (name, args.get('action')) in policy.HERMES_REFUSED:
        raise Refused('not_allowed', 'Extension development is not offered to OM Hermes.')
    if name not in policy.ALWAYS:
        ctl.control.check(session, mutating=False)
    if name == 'browser_status':
        return text_result(ctl.status(session))
    if name == 'browser_guide':
        topic = args.get('topic')
        if topic is not None and not isinstance(topic, str):
            raise Refused('invalid', 'browser_guide topic must be a string.')
        if set(args) - {'topic'}:
            raise Refused('invalid', 'browser_guide accepts only an optional topic.')
        return text_result(ctl.guide(topic))
    if name == 'browser_lease':
        return text_result(lease(ctl, session, args))
    if name == 'browser_wait':
        return text_result(await wait(ctl, args))
    if name == 'browser_request_control':
        if set(args) != {'purpose'}:
            raise Refused('invalid', 'browser_request_control takes exactly purpose.')
        return text_result(ctl.control.request_control(session, args['purpose']))
    if name == 'browser_login':
        if args.get('task_label'):
            session.purpose = plain_label(args['task_label'], 120)
        # The login runs as the controller's own task: a cancelled or dropped call stops the waiting, not the login.
        result = await ctl.logins.tool(session, args)
        if result.get('outcome') == 'refused' and result.get('signal') in ('lease_held', 'credential_flow') \
                and ctl.control.lease is not None and ctl.control.lease.session is not session:
            result = dict(result, **ctl.control.join(session, session.purpose or name))
            if result['signal'] == 'lease_held':
                result['message'] = str(ctl.control._held(session))
        return text_result(result, error=result.get('outcome') == 'refused')
    if name == 'browser_cert_accept':
        return text_result(await ctl.certs.tool(session, args))
    def sent():
        conn.mark_sent(ident)
    if name == 'browser_desktop':
        return await desktop(ctl, session, args, sent)
    if name == 'browser_cdp':
        return await cdp(ctl, session, args, sent)
    if name == 'browser_extension':
        return await extension(ctl, session, args, sent)
    if name == 'browser_downloads':
        return await downloads(ctl, args)
    raise Refused('not_allowed', name)


def lease(ctl, session, args) -> dict:
    action, control = args.get('action'), ctl.control
    if action == 'acquire':
        purpose = args.get('purpose') if isinstance(args.get('purpose'), str) else 'agent'
        return {'lease': control.acquire(session, purpose[:120] or 'agent', args.get('ttl_s')), 'epoch': control.epoch}
    if action == 'renew':
        return {'lease': control.renew(session, args.get('ttl_s')), 'epoch': control.epoch}
    if action == 'release':
        return {'released': control.release(session), 'epoch': control.epoch,
                'note': 'Releasing undoes nothing: every action already sent stays done.'}
    if action == 'status':
        return {'lease': control.state()['lease'], 'epoch': control.epoch, 'mode': control.mode}
    raise Refused('invalid', 'action is acquire, renew, release or status.')


async def wait(ctl, args) -> dict:
    events = ctl.control.events
    kinds = args.get('events') or None
    if kinds is not None and (not isinstance(kinds, list) or not all(isinstance(k, str) for k in kinds)):
        raise Refused('invalid', 'events is a list of event kinds.')
    since = args.get('since', 0)
    if not isinstance(since, int) or isinstance(since, bool) or since < 0:
        raise Refused('invalid', 'since is an event number.')
    timeout = args.get('timeout_s', 30)
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool):
        raise Refused('invalid', 'timeout_s is a number of seconds.')
    found = await events.wait(since or events.seq, kinds, min(max(0.0, float(timeout)), 60.0))
    return {'events': found[-50:], 'next': found[-1]['seq'] if found else (since or events.seq),
            'epoch': ctl.control.epoch, 'mode': ctl.control.mode}


async def desktop(ctl, session, args, sent=lambda: None) -> dict:
    action, d, control = args.get('action'), ctl.desktop, ctl.control
    if action == 'screenshot':
        control.check(session, mutating=False, reads_page=True)
        epoch, periods = control.epoch, control.stop_periods
        generation = session.view_generation
        data, width, height = await d.screenshot()
        if control.stop_periods != periods:
            return text_result({'done': True, 'note': STOP_SPANNED})
        control.observed(session, 'desktop', epoch, generation)
        return {'content': [{'type': 'image', 'data': base64.b64encode(data).decode(), 'mimeType': 'image/png'},
                            {'type': 'text', 'text': json.dumps({'width': width, 'height': height, 'epoch': epoch})}],
                'isError': False}
    if action == 'windows':
        control.check(session, mutating=False, reads_page=True)
        epoch, periods = control.epoch, control.stop_periods
        generation = session.view_generation
        found = await d.windows()
        if control.stop_periods != periods:
            return text_result({'done': True, 'note': STOP_SPANNED})
        control.observed(session, 'desktop', epoch, generation)
        return text_result({'windows': found, 'epoch': epoch})
    # Coordinates point at a look, and keys, text and focus act on the desktop as it is now: after an epoch change the
    # owner may have moved focus, so each needs a desktop look since then.
    view = 'desktop' if action in ('click', 'move', 'scroll', 'focus', 'key', 'type') else None
    if action in policy.CERT_BACKSTOP_DESKTOP:
        certificate_backstop(ctl, session)
    if action == 'clipboard_get':
        # Like every input, it waits for the latest requested clearing (Control.pending, at most 20 s) and then runs
        # whatever its result (#335: the clearing is hygiene, never a gate).
        text = await control.run_input(session, 'desktop clipboard', _marking(sent, d.clipboard_get), reads_page=True)
        return text_result({'text': text})
    def typing_check():
        control.check(session, mutating=True, view=view, reads_page=True)
        certificate_backstop(ctl, session)

    calls = {'focus': lambda: d.focus(args.get('window')),
             'key': lambda: d.key(args.get('keys')),
             'type': lambda: d.type(args.get('text'), check=typing_check),
             'click': lambda: d.click(args.get('x'), args.get('y'), args.get('button', 'left'), args.get('clicks', 1)),
             'move': lambda: d.move(args.get('x'), args.get('y')),
             'scroll': lambda: d.scroll(args.get('x'), args.get('y'), args.get('direction'), args.get('amount', 3)),
             'clipboard_set': lambda: d.clipboard_set(args.get('text'))}
    if action not in calls:
        raise Refused('invalid', 'Unknown desktop action.')
    async def send():
        if action in policy.CERT_BACKSTOP_DESKTOP:
            certificate_backstop(ctl, session)
        return await _marking(sent, calls[action])()
    await control.run_input(session, 'desktop ' + action, send, view=view, reads_page=True)
    return text_result({'done': action, 'epoch': control.epoch})


def certificate_backstop(ctl, session):
    """Check again after asynchronous preparation/queueing, immediately before any agent input is dispatched."""
    if session.principal.kind != 'owner' and ctl.certs.blocked():
        raise Refused('certificate_interstitial', CERT_INTERSTITIAL, targets=ctl.certs.showing(),
                      certificates=ctl.certs.status())


async def cdp(ctl, session, args, sent=lambda: None) -> dict:
    target, method, params = args.get('target'), args.get('method'), args.get('params') or {}
    timeout_ms = args.get('timeout_ms', 30000)
    if not isinstance(target, str) or not target or not isinstance(method, str) or not CDP_METHOD.fullmatch(method) \
            or not isinstance(params, dict) or not isinstance(timeout_ms, int) or not 1 <= timeout_ms <= 120000:
        raise Refused('invalid', 'browser_cdp takes target, method (Domain.method), params and timeout_ms.')

    certificate_backstop(ctl, session)
    own = own_extensions(ctl, session)
    if session.principal.kind != 'owner':
        if method in ('Page.navigate', 'Target.createTarget') and policy.names_private_site(params):
            raise Refused('private_site', PRIVATE_SITE)
        try:
            params = files.check_file_urls(ctl.config, params)
        except Refused:
            raise Refused('cdp_refused', 'Protected or invalid file target; nothing was sent.') from None
    code = policy.cdp_refusal(session.principal.kind, method, params, own)
    if code:
        raise Refused('cdp_refused', method + ' is not sent for agents (' + code + ').')
    if session.principal.kind != 'owner' and target in ctl.certs.tabs and method.startswith(policy.CERT_BACKSTOP_CDP):
        raise Refused('certificate_interstitial', CERT_INTERSTITIAL, targets=ctl.certs.showing())
    if ctl.engine.state != 'connected':
        raise Refused('engine_unavailable', 'The browser engine is ' + ctl.engine.state + '.')
    arrival = ctl.control.epoch
    ctl.control.check(session, mutating=method not in policy.CDP_READS, reads_page=True)
    staged = []
    if session.principal.kind != 'owner' and any(policy.file_url(v) for v in policy._strings(params)):
        try:
            params = await asyncio.to_thread(files.stage_file_urls, ctl.config,
                                             ctl.connections[session.id].engine.staging, params, staged=staged)
        except Refused:
            raise Refused('cdp_refused', 'Protected, changed or invalid file target; nothing was sent.') from None

    async def send():
        certificate_backstop(ctl, session)
        checked = {}
        if session.principal.kind != 'owner' and target != 'browser':
            # The engine checks the URL again right before it sends (expect_url): a page that went to a browser page
            # since (history.back()) is refused there (FINALB-7).
            checked = {'expect_url': await _not_reserved(ctl, target, method, own)}
        certificate_backstop(ctl, session)
        sent()                      # only now is it sent: a call still queued or looking its target up goes with its connection
        try:
            return await ctl.engine.call('cdp.send', {'target': target, 'method': method, 'params': params,
                                                      'timeout_ms': timeout_ms, 'agent': session.principal.kind != 'owner',
                                                      **checked}, timeout=timeout_ms / 1000 + 10)
        except EngineError as e:
            if e.kind == 'refused':
                raise Refused('cdp_refused', 'The engine refused ' + method + ' (' + e.reason + ').') from None
            return {'error': e.reason, 'message': str(e)}
        except EngineUnavailable as e:
            if not e.sent:
                raise Refused('engine_unavailable', 'The browser engine is not connected; nothing was sent.') from None
            raise Unknown('the browser engine restarted while it ran') from None
        except TimeoutError:
            raise Unknown('the engine did not answer in time') from None
    try:
        # Raw input acts on the page as it is now (focus, coordinates): it needs a look since the last epoch change.
        if method in policy.CDP_READS:
            ctl.control.check(session, mutating=False, reads_page=True)
            periods = ctl.control.stop_periods
            out = await send()
            if ctl.control.stop_periods != periods:
                return text_result({'done': True, 'note': STOP_SPANNED})
        else:
            out = await ctl.control.run_input(session, 'cdp ' + method, send, reads_page=True,
                                              view=policy.cdp_view(method), arrival=arrival)
    except Unknown:
        session.page_epoch = session.dialog_epoch = session.chooser_epoch = None
        raise
    except Refused:
        for batch in {pathlib.Path(p).parents[1] for p in staged}:
            files.clear_staging(batch)
        raise
    if (session.principal.kind != 'owner' and method == 'Page.navigate' and isinstance(out, dict)
            and (out.get('result') or {}).get('errorText') == MANAGED_NAVIGATION_BLOCK):
        return text_result(dict(out, message=PRIVATE_SITE_REDIRECT), error=True)
    return text_result(out, error=isinstance(out, dict) and 'error' in out)


async def _not_reserved(ctl, target: str, method: str, own=frozenset(), *, exact_page=False) -> str:
    """Raw CDP never reaches a page or worker of a reserved extension (its service worker can talk to the native host),
    a browser page or tool (chrome://extensions drives every extension; a DevTools page runs code where it inspects) or
    another extension's page or worker. The URL it checked."""
    try:
        info = await _engine(ctl, 'cdp.send', {'target': 'browser', 'method': 'Target.getTargetInfo',
                                               'params': {'targetId': target}}, timeout=15)
    except Unknown:
        raise Refused('engine_unavailable', 'The browser engine restarted; nothing was sent.') from None
    except Refused as r:
        if r.code == 'engine_unavailable':
            raise
        info = None
    target_info = ((info or {}).get('result') or {}).get('targetInfo') or {}
    url = target_info.get('url')
    if not isinstance(url, str) or (exact_page and (
            target_info.get('targetId') != target or target_info.get('type') != 'page')):
        raise Refused('target_gone', 'Target ' + target + ' is not known (or it closed); nothing was sent.')
    if policy.reserved_extension(url):
        raise Refused('cdp_refused', method + ' is not sent for agents (extension_reserved).')
    if policy.privileged_url(url, own):
        raise Refused('cdp_refused', method + ' is not sent for agents (privileged_page).')
    return url


async def _engine(ctl, method: str, params: dict, timeout: float = 60):
    try:
        return await ctl.engine.call(method, params, timeout=timeout)
    except EngineUnavailable as e:
        if e.sent:
            raise Unknown('the browser engine restarted while it ran') from None
        raise Refused('engine_unavailable', 'The browser engine is ' + ctl.engine.state + '.') from None
    except EngineError as e:
        raise Refused('engine_refused' if e.kind == 'refused' else 'engine_failed', method + ': ' + e.reason) from None
    except TimeoutError:
        raise Unknown('the engine did not answer in time') from None


async def load_extension(ctl, folder: pathlib.Path, principal: str | None = None) -> tuple:
    """Load (or load again) an unpacked folder that files.check_extension passed; its id. The browser loads a checked
    copy only the controller writes (files.stage_extension), so neither a change to the folder after the check nor the
    extension reloading itself loads anything unchecked. Refused when the load would replace an extension CE did not
    load for an agent (the launcher's, the owner's), or one another principal loaded (`principal`: the caller's kind;
    None when CE loads its registry again). A load that still comes back under a reserved id is undone at once:
    the CE extension is loaded again from its installed folder, or the impostor is uninstalled. While a load runs, the
    native host is not served (server.Controller.plain), so nothing that briefly held the CE id gets an answer."""
    lock = ctl.extension_locks.setdefault(str(folder), asyncio.Lock())
    async with lock:            # one copy and load at a time per folder (an agent's reload and a reapply)
        return await _load_copy(ctl, folder, principal)


def _may_take(ctl, expected: str, loaded: set, principal: str | None):
    """Refused when a load under this id would replace an extension CE did not load for an agent, or one another
    principal loaded."""
    if expected in loaded and ctl.extensions.path_of(expected) is None:
        raise Refused('extension_not_yours', 'This folder would replace extension ' + expected + ', which OS did not '
                      'load for an agent (the owner or OS loaded it). Use a manifest key of your own, or none.')
    holder = ctl.extensions.principal_of(expected)
    if principal not in (None, 'owner') and holder not in (None, principal):
        # FINALB-6: its pages are only its loading principal's (ids_of); a load under its id would take them over.
        raise Refused('extension_not_yours', 'This folder would replace extension ' + expected + ', which another '
                      'principal (' + holder + ') loaded. Use a manifest key of your own (a folder without one gets its '
                      'id from its path: load your own copy).')


async def _load_copy(ctl, folder: pathlib.Path, principal: str | None = None) -> tuple:
    loaded = {e.get('id') for e in (await _engine(ctl, 'ext.list', {}))['extensions'] if isinstance(e, dict)}
    # Checked before the copy changes: an extension reloading itself reloads its copy, so a refused load must leave the
    # copy as it was (else the next self-reload would take the id it was refused). The copy's own id (its key, or its
    # path) is checked again once staged: a folder that changed in between loses its copy.
    manifest = files.read_manifest(folder)
    _may_take(ctl, files.manifest_ids(folder, manifest)[0] if 'key' in manifest
              else files.extension_id(str(files.extension_copy(ctl.config, folder)).encode()), loaded, principal)
    copy, skipped = await asyncio.to_thread(files.stage_extension, ctl.config, folder)
    expected, _ = files.manifest_ids(copy)
    try:
        _may_take(ctl, expected, loaded, principal)
    except Refused:
        await asyncio.to_thread(files.clear_staging, copy)
        raise
    ctl.extension_loads += 1
    try:
        got = (await _engine(ctl, 'ext.load', {'path': str(copy)})).get('id')
        if got in files.RESERVED_EXTENSION_IDS:
            undone = await restore_ce_extension(ctl)
            if undone:
                ctl.log('<3>ce-browser-controller: a load of ' + str(folder)[:200] + ' came back as the OS extension; '
                        + undone + '.')
                raise Refused('extension_reserved', 'The folder changed while it loaded and took the OS Password '
                              'Manager\'s id. OS undid that (' + undone + '); nothing of it stays loaded.')
            ctl.log('<3>ce-browser-controller: a load of ' + str(folder)[:200] + ' came back as the OS extension, and '
                    'OS could not undo it: the native host is not served until OM Browser restarts.')
            raise Refused('extension_reserved', 'The folder changed while it loaded and took the OS Password Manager\'s '
                          'id, and OS could not undo that: the OS extension\'s native host is not served until OS '
                          'Browser restarts (browser_status shows it). Tell the owner.')
        if got != expected and got in loaded and ctl.extensions.path_of(got) is None:
            # It replaced an extension CE did not load (the folder took that extension's key after the check). That
            # cannot be undone here without destroying the original's data: it is refused, logged and shown in status.
            ctl.log('<3>ce-browser-controller: a load of ' + str(folder)[:200] + ' replaced extension ' + str(got)[:40]
                    + ', which OS did not load for an agent.')
            ctl.extensions.errors[str(folder)] = 'replaced ' + str(got)[:40]
            raise Refused('extension_replaced', 'The folder changed while it loaded and replaced extension ' + str(got)
                          + ', which OS did not load for an agent; OS cannot undo that (browser_status shows it).')
        if got != expected:
            raise Refused('extension_changed', 'The folder changed while it loaded (it came back as ' + str(got)
                          + ', not ' + expected + '). OS did not register it: check browser_extension list.')
        return got, skipped
    finally:
        ctl.extension_loads -= 1


async def restore_ce_extension(ctl) -> str | None:
    """The CE extension back under its id after a load replaced it: loaded again from its installed folder, or, if
    that fails, the replacement uninstalled. What was done, or None when neither worked: the native host then stays
    unserved until an engine connection finds the CE id loaded from the installed folder, or not at all
    (server.Controller.check_ce_extension), and status says so."""
    ctl.mark_native_suspect(True)
    for method, params in (('ext.load', {'path': str(files.CE_EXTENSION)}),
                           *(('ext.uninstall', {'id': i}) for i in sorted(files.RESERVED_EXTENSION_IDS))):
        try:
            result = await ctl.engine.call(method, params, timeout=60)
        except (EngineError, EngineUnavailable, TimeoutError):
            continue
        if method == 'ext.uninstall' or (result or {}).get('id') in files.RESERVED_EXTENSION_IDS:
            ctl.mark_native_suspect(False)
            return ('the OS extension is loaded again from its installed folder' if method == 'ext.load'
                    else 'the extension under the OS id is uninstalled')
    return None


async def extension(ctl, session, args, sent=lambda: None) -> dict:
    action, control, registry = args.get('action'), ctl.control, ctl.extensions
    ext_id = args.get('id')
    # Extension input obeys owner control; Stop also blocks log reads.
    agent = session.principal.kind != 'owner'
    if action == 'list':
        loaded = (await _engine(ctl, 'ext.list', {}))['extensions']
        return text_result({'extensions': loaded, 'registered': registry.items, 'errors': registry.errors})
    if action == 'load':
        folder = files.check_extension(ctl.config, args.get('path'))
        loaded, skipped = await control.run_input(session, 'extension load',
                                                  _marking(sent, lambda: load_extension(ctl, folder, session.principal.kind)),
                                                  reads_page=agent)
        registry.add(str(folder), loaded, session.principal.kind + ' ' + session.label, iso(time.time()))
        return text_result({'id': loaded, 'path': str(folder), **_left_out(skipped),
                            'note': 'Loaded for this browser session from a checked copy of the folder (OS loads it again '
                                    'after a browser restart). Load or reload it with browser_extension to take changes: '
                                    'the extension reloading itself reloads the copy.'})
    if not isinstance(ext_id, str):
        raise Refused('invalid', 'This action takes the extension id.')
    if ext_id in files.RESERVED_EXTENSION_IDS:
        raise Refused('extension_reserved', 'The OS Password Manager extension is OS\'s own: agents do not reload, '
                      'uninstall or drive it.')
    holder = registry.principal_of(ext_id)
    if agent and holder not in (None, session.principal.kind):
        # FINALB-6: another principal's extension is not this one's to reload, uninstall (and then load its id) or drive.
        raise Refused('extension_not_yours', 'Extension ' + ext_id + ' is another principal\'s (' + holder + '): only '
                      'the principal that loaded it reloads, uninstalls or drives it.')
    if agent and holder is None and action != 'reload':
        # DELTA2B-3: nor one no agent loaded (the owner's own, CE's): its data, its action, its pages, its worker's logs.
        raise Refused('extension_not_yours', 'Extension ' + ext_id + ' was not loaded by an agent with browser_extension '
                      'load: agents uninstall, drive or read the logs of only the extensions they loaded.')
    if action == 'logs':
        if agent:
            control.check(session, mutating=False, reads_page=True)
        periods = control.stop_periods
        params = {'id': ext_id, **{k: args[k] for k in ('since', 'limit') if k in args}}
        out = await _engine(ctl, 'ext.sw_logs', params)
        return text_result({'done': True, 'note': STOP_SPANNED} if agent and control.stop_periods != periods else out)
    if action == 'reload':
        # Only what CE loaded for an agent, from the folder it was loaded from, checked again (its key may have changed).
        folder = registry.path_of(ext_id)
        if folder is None:
            raise Refused('not_dev_loaded', 'Only extensions loaded with browser_extension load are reloaded; this one '
                          'was loaded by the owner or by OS.')
        folder = files.check_extension(ctl.config, folder)
        loaded, skipped = await control.run_input(session, 'extension reload',
                                                  _marking(sent, lambda: load_extension(ctl, folder, session.principal.kind)),
                                                  reads_page=agent)
        registry.add(str(folder), loaded, session.principal.kind + ' ' + session.label, iso(time.time()))
        return text_result({'id': loaded, 'path': str(folder), **_left_out(skipped)})
    if action == 'uninstall':
        result = await control.run_input(session, 'extension uninstall', _marking(sent, lambda: _engine(
            ctl, 'ext.uninstall', {'id': ext_id})))
        source = registry.path_of(ext_id)
        if registry.remove(ext_id) and source:          # its checked copy goes too
            await asyncio.to_thread(files.clear_staging, files.extension_copy(ctl.config, pathlib.Path(source)))
        return text_result(result)
    if action in ('trigger_action', 'open_popup'):
        tab = args.get('tab_target_id')
        if not isinstance(tab, str) or not tab:
            raise Refused('invalid', 'tab_target_id names the tab (or page) the action is for.')
        result = await control.run_input(session, 'extension action', _marking(sent, lambda: _engine(
            ctl, 'ext.trigger_action', {'id': ext_id, 'tab_target_id': tab})), reads_page=agent)
        return text_result(result)
    if action == 'open_options':
        folder = registry.path_of(ext_id)
        page = files.options_page(files.check_extension(ctl.config, folder)) if folder else None
        if not page:
            raise Refused('no_options_page', 'No options page is known for this extension (load it with browser_extension).')
        url = 'chrome-extension://' + ext_id + '/' + page
        result = await control.run_input(session, 'extension options', _marking(sent, lambda: _engine(
            ctl, 'cdp.send', {'target': 'browser', 'method': 'Target.createTarget', 'params': {'url': url}})),
            reads_page=agent)
        return text_result({'opened': url, 'target_id': ((result or {}).get('result') or {}).get('targetId')})
    raise Refused('invalid', 'Unknown extension action.')


def _left_out(skipped: list) -> dict:
    """What a load says about the paths its copy left out (links, special files, keys and credentials)."""
    if not skipped:
        return {}
    return {'left_out': skipped[:files.SKIPPED_NAMED] + (['…'] if len(skipped) > files.SKIPPED_NAMED else []),
            'left_out_why': 'OS copies the folder before the browser loads it and leaves out links, special files, '
                            'and key, credential and environment files.'}


def _download(entry: dict, *, include_attribution=False) -> dict:
    """A download as agents see it: the source origin, never the full URL (it can carry a token)."""
    result = {k: entry.get(k) for k in ('guid', 'suggested_filename', 'state', 'received_bytes', 'total_bytes',
                                       'file_path', 'source', 'started_at')} | {'origin': origin_of(entry.get('url'))}
    if entry.get('state') == 'interrupted' and isinstance(entry.get('reason'), str):
        result['reason'] = entry['reason']
    if include_attribution:
        frame = entry.get('frame_id')
        observed = result['source'] == 'cdp' and result['started_at'] and isinstance(frame, str) and frame
        result.update(frame_id=frame if observed else None, target_id=None)
    return result


def _latest_finished(items, done, within: float = 120.0):
    """Without a guid, `wait` means the download the agent just started: when none is running, the newest one that
    started in the last two minutes and has finished (a small file finishes before the agent asks)."""
    import datetime
    items = list(items)
    if any(d.get('state') not in done for d in items):
        return None
    now = datetime.datetime.now(datetime.timezone.utc)
    recent = []
    for d in items:
        try:
            started = datetime.datetime.fromisoformat(str(d.get('started_at')).replace('Z', '+00:00'))
        except ValueError:
            continue
        if started.tzinfo and (now - started).total_seconds() <= within:
            recent.append((started, d))
    return max(recent, key=lambda x: x[0])[1] if recent else None


async def downloads(ctl, args) -> dict:
    action = args.get('action')
    include_attribution = args.get('include_attribution') is True
    if action == 'list':
        items = (await _engine(ctl, 'downloads.list', {}))['downloads']
        return text_result({'downloads': [_download(d, include_attribution=include_attribution) for d in items],
                            'folder': str(ctl.config.downloads)})
    if action == 'wait':
        guid, timeout = args.get('guid'), args.get('timeout_s', 60)
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or (guid is not None and not isinstance(guid, str)):
            raise Refused('invalid', 'timeout_s is a number of seconds and guid a download id.')
        done = ('completed', 'canceled', 'interrupted', 'ended_unknown')
        current = ctl.downloads.get(guid) if guid else _latest_finished(ctl.downloads.values(), done)
        if current and current.get('state') in done:
            return text_result({'download': _download(current, include_attribution=include_attribution)})
        events = ctl.control.events
        seq = events.seq
        loop = asyncio.get_running_loop()
        deadline = loop.time() + min(max(0.0, float(timeout)), 120.0)
        while True:
            for e in await events.wait(seq, ['download'], max(0.0, deadline - loop.time())):
                seq = max(seq, e['seq'])
                if (not guid or e.get('guid') == guid) and e.get('state') in done:
                    row = ctl.downloads.get(e.get('guid'), e)
                    return text_result({'download': _download(row, include_attribution=include_attribution)})
            if loop.time() >= deadline:
                return text_result({'download': None, 'timed_out': True})
    if action == 'verify':
        path = args.get('path')
        if path is None and isinstance(args.get('guid'), str) and isinstance(ctl.downloads.get(args['guid']), dict):
            path = (ctl.downloads.get(args['guid']) or {}).get('file_path')
        return text_result(await asyncio.to_thread(files.verify_download, ctl.config, path, sha256=args.get('sha256'),
                                                   size=args.get('size')))
    raise Refused('invalid', 'action is list, wait or verify.')
