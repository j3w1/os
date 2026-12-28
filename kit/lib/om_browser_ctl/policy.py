"""The reviewed tool policy: which Playwright MCP tools agents get, how each call is treated, the CE
tools' own definitions, and what raw CDP agents may not send.

Each allowed engine tool has a class:
- read: needs no lease (a snapshot, a screenshot, the console);
- input: needs the lease (taken automatically when free), runs one at a time, and drives the
  session's own tab, which it must have chosen first (browser_tabs new or select);
- view 'page': points at snapshot refs or page coordinates, or acts on the page as it is now (keys go
  to whatever has focus, the history, a tab by its place in the list), so the session must have looked
  at the page since the last epoch change: after a takeover the owner may have moved focus, opened a
  dialog or other tabs; view 'dialog' (a dialog answer) and 'chooser' (a file chooser's answer) also
  take a look at that open dialog or chooser itself, the only answer Playwright MCP gives while one is
  open;
- reads_page: shows page content (input values included), so it follows the Stop gate;
  the engine silently masks text it filled;
- upload: names local files, which the controller checks per principal and stages.

Playwright MCP 0.0.83 tools that are not listed are not offered (EXCLUDED says why), and
browser_run_code_unsafe, browser_install and browser_close are never available (the engine refuses them too).
"""
from __future__ import annotations

import dataclasses
import pathlib
import re
import unicodedata
import urllib.parse

import om_browser_native
import om_browser_instances as instances
from om_core import VIEWER_NAME
from om_phone_cards import PHONE_ID

READ, INPUT = 'read', 'input'


@dataclasses.dataclass(frozen=True)
class Tool:
    kind: str
    view: str | None = None        # 'page': refs or page coordinates
    reads_page: bool = False
    observes: bool = False          # a fresh look at the page
    upload: bool = False


ENGINE_TOOLS = {
    # Looking (no lease).
    'browser_snapshot': Tool(READ, reads_page=True, observes=True),
    'browser_take_screenshot': Tool(READ, reads_page=True, observes=True),
    'browser_find': Tool(READ, reads_page=True),
    'browser_console_messages': Tool(READ, reads_page=True),
    'browser_console_clear': Tool(READ),
    'browser_network_requests': Tool(READ, reads_page=True),
    'browser_network_request': Tool(READ, reads_page=True),
    'browser_network_clear': Tool(READ),
    'browser_pdf_save': Tool(READ, reads_page=True),
    'browser_wait_for': Tool(READ, reads_page=True),
    'browser_verify_element_visible': Tool(READ, reads_page=True),
    'browser_verify_list_visible': Tool(READ, reads_page=True),
    'browser_verify_text_visible': Tool(READ, reads_page=True),
    'browser_verify_value': Tool(READ, reads_page=True),
    'browser_generate_locator': Tool(READ, reads_page=True),
    'browser_get_config': Tool(READ),
    'browser_webmcp_list': Tool(READ, reads_page=True),
    'browser_cookie_list': Tool(READ, reads_page=True),
    'browser_cookie_get': Tool(READ, reads_page=True),
    'browser_storage_state': Tool(READ, reads_page=True),
    'browser_localstorage_list': Tool(READ, reads_page=True),
    'browser_localstorage_get': Tool(READ, reads_page=True),
    'browser_sessionstorage_list': Tool(READ, reads_page=True),
    'browser_sessionstorage_get': Tool(READ, reads_page=True),
    'browser_tabs': Tool(INPUT),                 # action list is read-only (classify)
    # Acting (lease).
    'browser_navigate': Tool(INPUT),
    'browser_navigate_back': Tool(INPUT, view='page'),
    'browser_navigate_forward': Tool(INPUT, view='page'),
    'browser_reload': Tool(INPUT, view='page'),
    'browser_click': Tool(INPUT, view='page'),
    'browser_hover': Tool(INPUT, view='page'),
    'browser_drag': Tool(INPUT, view='page'),
    'browser_select_option': Tool(INPUT, view='page'),
    'browser_check': Tool(INPUT, view='page'),
    'browser_uncheck': Tool(INPUT, view='page'),
    'browser_type': Tool(INPUT, view='page'),
    'browser_fill_form': Tool(INPUT, view='page'),
    'browser_press_key': Tool(INPUT, view='page'),
    'browser_press_sequentially': Tool(INPUT, view='page'),
    'browser_keydown': Tool(INPUT, view='page'),
    'browser_keyup': Tool(INPUT, view='page'),
    'browser_mouse_click_xy': Tool(INPUT, view='page'),
    'browser_mouse_move_xy': Tool(INPUT, view='page'),
    'browser_mouse_down': Tool(INPUT, view='page'),
    'browser_mouse_up': Tool(INPUT, view='page'),
    'browser_mouse_drag_xy': Tool(INPUT, view='page'),
    'browser_mouse_wheel': Tool(INPUT, view='page'),
    'browser_file_upload': Tool(INPUT, view='chooser', upload=True),   # the chooser open now
    'browser_drop': Tool(INPUT, view='page', upload=True),
    'browser_handle_dialog': Tool(INPUT, view='dialog'),       # a look at the page, or at the dialog itself
    'browser_evaluate': Tool(INPUT, view='page', reads_page=True),
    'browser_webmcp_call': Tool(INPUT, view='page', reads_page=True),
}

#: Never offered, whatever an allowlist says.
NEVER = frozenset({'browser_run_code_unsafe', 'browser_install', 'browser_close'})
#: Reviewed out of 0.0.83, with the reason (docs/browser/BROWSER.md lists them).
EXCLUDED = {
    'browser_resize': 'the window belongs to the shared display, and a viewport override on a shared tab outlives the '
                      'agent\'s session',
    'browser_emulate_media': 'an emulation override on a shared tab outlives the agent\'s session',
    'browser_route': 'request mocking applies to the owner\'s whole browser context',
    'browser_unroute': 'request mocking applies to the owner\'s whole browser context',
    'browser_route_list': 'request mocking is not offered',
    'browser_network_state_set': 'offline mode applies to the owner\'s whole browser context',
    'browser_cookie_set': 'session fixation across the owner\'s accounts',
    'browser_cookie_delete': 'signs the owner out of sites',
    'browser_cookie_clear': 'signs the owner out of every site',
    'browser_set_storage_state': 'bulk import over the owner\'s sessions',
    'browser_localstorage_set': 'site storage of the owner', 'browser_localstorage_delete': 'site storage of the owner',
    'browser_localstorage_clear': 'site storage of the owner',
    'browser_sessionstorage_set': 'site storage of the owner', 'browser_sessionstorage_delete': 'site storage of the owner',
    'browser_sessionstorage_clear': 'site storage of the owner',
    'browser_start_tracing': 'captures the owner\'s pages and typing', 'browser_stop_tracing': 'captures are not offered',
    'browser_start_recording': 'captures the owner\'s pages and typing', 'browser_stop_recording': 'captures are not offered',
    'browser_start_video': 'captures the owner\'s pages', 'browser_stop_video': 'captures are not offered',
    'browser_video_chapter': 'captures are not offered', 'browser_video_show_actions': 'captures are not offered',
    'browser_video_hide_actions': 'captures are not offered',
    'browser_highlight': 'overlays on shared pages', 'browser_hide_highlight': 'overlays on shared pages',
    'browser_annotate': 'overlays on shared pages',
    'browser_resume': 'pausing scripts on shared pages is not offered',
}

def classify(name: str, args: dict) -> tuple:
    """(kind, view) of one engine tool call: browser_tabs list only reads; closing or selecting a tab by its index
    points at the tab list as the session last saw it."""
    tool = ENGINE_TOOLS[name]
    if name == 'browser_tabs' and args.get('action') == 'list':
        return READ, None
    if name == 'browser_tabs' and args.get('action') in ('close', 'select') and args.get('index') is not None:
        return INPUT, 'page'
    return tool.kind, tool.view


#: Raw CDP that runs code in the page or acts on it as it is now, as browser_evaluate, an answer to a dialog, a reload or
#: a step back or forward do (each of which needs a look).
CDP_ACTS = frozenset({'Runtime.evaluate', 'Runtime.callFunctionOn', 'Runtime.runScript', 'Page.handleJavaScriptDialog',
                      'Page.reload', 'Page.navigateToHistoryEntry', 'Page.setDocumentContent',
                      'Debugger.evaluateOnCallFrame', 'Debugger.setScriptSource'})


def cdp_view(method: str) -> str | None:
    """The view raw CDP input needs: Input.* acts on the page as it is now (focus, page coordinates), and so does code
    run in it or a DOM call (FINALB-13)."""
    return 'page' if method.startswith(('Input.', 'DOM.')) or method in CDP_ACTS else None


# ---------- uploads ----------

#: Never uploaded from inside an allowed folder: keys, credentials and environment files.
SECRET_NAMES = re.compile(r'(?:\.env(?:\..*)?|.*\.pem|.*\.key|.*\.p12|.*\.pfx|id_(?:rsa|dsa|ecdsa|ed25519)(?:\.pub)?|'
                          r'\.netrc|\.git-credentials|\.npmrc|\.pypirc|credentials(?:\.json)?|auth\.json|'
                          r'.*\.kdbx|.*keyring.*)\Z', re.I)
SECRET_DIRS = frozenset({'.ssh', '.gnupg', '.aws', '.docker', 'keyrings', '.password-store'})
MAX_UPLOAD_FILES = 32
MAX_SESSION_UPLOAD_FILES = 256
MAX_UPLOAD_BYTES = 512 * 1024 * 1024


def file_policy(config) -> dict:
    """Original file targets reuse upload exclusions, with OS and Infisical state protected too."""
    roots = [config.state, config.home / '.local/state/om', config.home / '.config/om',
             config.home / '.local/share/om', pathlib.Path('/etc/om'), pathlib.Path('/var/lib/om'),
             pathlib.Path('/proc'), pathlib.Path('/sys'), pathlib.Path('/dev'), config.uploads, config.extension_copies]
    for instance in instances.INSTANCES.values():
        roots.extend([config.home / instance.state.relative_to(instances.HOME),
                      config.home / instance.data.relative_to(instances.HOME), instance.runtime, instance.api])
    return {'secret_dirs': sorted(SECRET_DIRS | {'.infisical', 'infisical', 'infisical-keyring'}),
            'blocked_roots': [str(p) for p in roots]}


def upload_roots(config, principal: str) -> tuple:
    names = config.upload_roots_hermes if principal == 'hermes' else config.upload_roots_owner
    return tuple(config.home / n for n in names)


# ---------- raw CDP ----------

#: Raw CDP methods agents may not send (the owner's own sessions may): session import/clear,
#: and extension loading, which goes through browser_extension and its folder rules. Certificate-error overrides
#: switch Chromium's certificate checks off for every site (R12: never a global override); the engine refuses them
#: for everyone (engine/lib/policy.js), and they are listed here so an agent's call never reaches it.
CDP_READS = frozenset({'Network.getAllCookies', 'Network.getCookies', 'Storage.getCookies',
                       'DOMStorage.getDOMStorageItems'})

CDP_REFUSED = {
    'Network.setCookie': 'session_import',
    'Network.setCookies': 'session_import', 'Storage.setCookies': 'session_import',
    'Network.deleteCookies': 'session_import', 'Network.clearBrowserCookies': 'session_import',
    'Storage.clearCookies': 'session_import', 'Storage.clearDataForOrigin': 'session_import',
    'Storage.clearDataForStorageKey': 'session_import',
    'Security.setIgnoreCertificateErrors': 'certificate_override',
    'Security.setOverrideCertificateErrors': 'certificate_override',
    'Security.handleCertificateError': 'certificate_override',
}


#: Raw CDP that hands local files to a page: uploads go through browser_file_upload, its folder rules and staging.
CDP_FILES = frozenset({'DOM.setFileInputFiles', 'Input.dispatchDragEvent', 'Input.setInterceptDrags',
                       'Page.setInterceptFileChooserDialog'})
#: A chain of schemes that ends in file: (file:, view-source:file:, filesystem:file:), as Chromium reads a URL:
#: tabs and newlines anywhere and leading or trailing C0 controls and spaces do not count, nor do they where a
#: nesting scheme starts its inner URL (view-source: file:).
SCHEME_CHAIN = r'(?:(?:view-source|filesystem|blob):[\x00-\x20]*|[a-z][a-z0-9+.-]*:)*?'
FILE_URL = re.compile(SCHEME_CHAIN + 'file:')
#: The same chain ending in javascript: (FINALB-1): Chromium runs one in the document the tab shows, so a navigation to
#: it runs code in the page, so agents use browser_evaluate with its control and view checks instead.
JAVASCRIPT_URL = re.compile(SCHEME_CHAIN + 'javascript:')
#: The same chain ending in a scheme of the browser's own pages and tools (chrome:, chrome-untrusted:, devtools: and
#: its old name chrome-devtools:, and every other chrome-*: scheme) or of an extension's pages (chrome-extension:),
#: slash-less and in any case included. chrome://extensions drives every extension, the Password Manager included
#: (it disables one, or opens DevTools on its service worker, where code runs as that extension).
PRIVILEGED_URL = re.compile(SCHEME_CHAIN + r'(chrome(?:-[a-z]+)*|devtools):(.*)', re.S)
#: Raw CDP parameters that name an execution context: one of them is the content-script world of an extension,
#: the CE extension's on every http(s) page, whose messages its service worker trusts.
CONTEXT_PARAMS = frozenset({'contextId', 'executionContextId', 'uniqueContextId', 'executionContextName'})
#: Extension ids only CE loads: the Password Manager's, which its native host trusts. No agent loads, reloads or
#: uninstalls an extension with one of them, and no agent but the owner opens, drives or reaches one of their pages
#: or workers, which hold the extension's own APIs (the native host's among them).
RESERVED_EXTENSION_IDS = frozenset({om_browser_native.EXTENSION_ID})
#: Engine tools that run an agent's code in a page.
RUNS_CODE = frozenset({'browser_evaluate', 'browser_webmcp_call'})
#: The only engine tools agents use while a tab shows a browser page or another extension's page: to leave it.
WHILE_RESERVED = frozenset({'browser_tabs', 'browser_navigate'})


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v)


def _urls(value):
    """The strings under a `url` key, at any depth: what navigates (browser_navigate and browser_tabs new, raw
    Page.navigate and Target.createTarget)."""
    if isinstance(value, dict):
        for k, v in value.items():
            if k == 'url' and isinstance(v, str):
                yield v
            else:
                yield from _urls(v)
    elif isinstance(value, list):
        for v in value:
            yield from _urls(v)


def _url_text(text: str) -> str:
    """A string as Chromium's URL parser reads it: tabs and newlines anywhere and leading or trailing C0 controls and
    spaces do not count; schemes in any case."""
    return re.sub(r'[\t\n\r]', '', text).strip('\x00\x01\x02\x03\x04\x05\x06\x07\x08\x0b\x0c\x0e\x0f\x10\x11'
                                                '\x12\x13\x14\x15\x16\x17\x18\x19\x1a\x1b\x1c\x1d\x1e\x1f ').lower()


def file_url(text: str) -> bool:
    return bool(FILE_URL.match(_url_text(text)))


def javascript_url(text: str) -> bool:
    return bool(JAVASCRIPT_URL.match(_url_text(text)))


def names_private_site(args) -> bool:
    for value in _urls(args):
        text = _url_text(value).removeprefix('view-source:').lstrip()
        # Chromium accepts omitted, repeated and backslash separators for HTTP(S).
        text = re.sub(r'^(https?:)/*', r'\1//', text.replace('\\', '/'))
        try:
            url = urllib.parse.urlsplit(text)
        except ValueError:
            continue
        if url.scheme in ('http', 'https') and url.hostname:
            host = urllib.parse.unquote(url.hostname).lower().removesuffix('.')
            if host == VIEWER_NAME:
                return True
    return False


def extension_of(text: str) -> str | None:
    """The extension id a chrome-extension: URL names (also nested in view-source:, blob:, filesystem:), as Chromium
    reads its host: slashes or backslashes before it, percent-decoded, folded; '' when it is no plain id. None when the
    string is no chrome-extension: URL."""
    found = PRIVILEGED_URL.match(_url_text(text))
    if not found or found.group(1) != 'chrome-extension':
        return None
    host = re.split(r'[/\\?#]', found.group(2).lstrip('/\\'), maxsplit=1)[0]
    host = unicodedata.normalize('NFKC', urllib.parse.unquote(host)).lower()
    return host if re.fullmatch(r'[a-p]{32}', host) else ''


def names_extension_page(args) -> bool:
    """Whether any argument names an extension's page (chrome-extension:, also nested in view-source:, blob:,
    filesystem:)."""
    return any(extension_of(v) is not None for v in _strings(args or {}))


def privileged_url(text: str, own=frozenset()) -> bool:
    """Whether a string is a URL of the browser's own pages or tools, or of an extension's pages other than those in
    `own` (the extensions the caller's principal loaded)."""
    found = PRIVILEGED_URL.match(_url_text(text))
    return bool(found) and (found.group(1) != 'chrome-extension' or extension_of(text) not in own)


#: Browser pages that are open in ordinary use and drive nothing: the New Tab page (every new tab, and the browser's
#: start) and the network error page every failed navigation shows. Agents still never open them by URL.
EVERYDAY_PAGES = frozenset({('chrome', 'newtab'), ('chrome', 'new-tab-page'), ('chrome', 'new-tab-page-third-party'),
                            ('chrome-search', 'local-ntp'), ('chrome-search', 'most-visited')})


def browser_page(text: str) -> str | None:
    """Which of the browser's own pages or tools a page's URL is: 'devtools' (a DevTools window, which Playwright does
    not list as a tab), 'browser' (chrome:, chrome-untrusted: and the other chrome-*: pages), or None: not one, an
    extension's page, the network error page (chrome-error:) or an EVERYDAY_PAGES page."""
    found = PRIVILEGED_URL.match(_url_text(text))
    if not found or found.group(1) in ('chrome-extension', 'chrome-error'):
        return None
    host = re.split(r'[/\\?#]', found.group(2).lstrip('/\\'), maxsplit=1)[0]
    if (found.group(1), host) in EVERYDAY_PAGES:
        return None
    return 'devtools' if found.group(1) in ('devtools', 'chrome-devtools') else 'browser'


def reserved_extension(text: str) -> bool:
    """Whether a string names a reserved extension: its id anywhere, also after the percent-decoding, the Unicode
    folding and the deletions Chromium's host parsing applies (chrome-extension://%6Dknac..., full-width letters, a
    soft hyphen or a zero-width space inside the id): only letters and digits are compared."""
    for form in (text, urllib.parse.unquote(text)):
        normal = re.sub(r'[^a-z0-9]', '', unicodedata.normalize('NFKC', form).lower())
        if any(ext_id in normal for ext_id in RESERVED_EXTENSION_IDS):
            return True
    return False


def _keys(value):
    if isinstance(value, dict):
        for k, v in value.items():
            yield k
            yield from _keys(v)
    elif isinstance(value, list):
        for v in value:
            yield from _keys(v)


def engine_refusal(principal: str, args, own=frozenset()) -> str | None:
    """A refusal code for an engine tool call by this principal, or None: like raw CDP, no agent but the owner names
    javascript: URL as a URL (`url`), a reserved extension's pages, the browser's own pages, or the pages of an
    extension its principal did not load (`own`: the ones it did)."""
    if principal == 'owner':
        return None
    strings = list(_strings(args or {}))
    # File URLs are normalized and checked against the upload secret exclusions in files.check_file_urls.
    if any(javascript_url(v) for v in _urls(args or {})):        # a URL: typed text is no navigation (DELTA2B-11)
        return 'javascript_url'
    if any(reserved_extension(v) for v in strings):
        return 'extension_reserved'
    if any(privileged_url(v, own) for v in strings):
        return 'privileged_page'
    return None


def cdp_refusal(principal: str, method: str, params, own=frozenset()) -> str | None:
    """A refusal code for a raw CDP call by this principal, or None. The engine refuses its own list
    (closing or crashing the browser, download redirection, session plumbing) for everyone."""
    if principal == 'owner':
        return None
    if method.startswith('Extensions.'):
        return 'use_browser_extension'
    if method in CDP_REFUSED:
        return CDP_REFUSED[method]
    if method in CDP_FILES:
        return 'use_browser_file_upload'
    if CONTEXT_PARAMS & set(_keys(params or {})):
        return 'execution_context'
    # File URLs have their own path check; javascript: still requires browser_evaluate's input gates.
    if any(javascript_url(v) for v in _urls(params or {})):
        return 'javascript_url'
    if any(reserved_extension(v) for v in _strings(params or {})):
        return 'extension_reserved'
    if any(privileged_url(v, own) for v in _strings(params or {})):
        return 'privileged_page'
    return None


# ---------- the CE tools ----------

def _schema(properties: dict, required=()) -> dict:
    return {'type': 'object', 'properties': properties, 'required': list(required), 'additionalProperties': False}


OM_TOOLS = [
    {'name': 'browser_status',
     'description': 'OM Browser state: browser and engine, key store, who holds control (lease), the control epoch, '
                    'your view, auth waits, downloads and dialogs that block the engine. Read first.',
     'inputSchema': _schema({})},
    {'name': 'browser_guide',
     'description': 'OM Browser guide. Omit topic for a compact index; pass topic (e.g. etiquette, snapshot, '
                    'logins, phones, or all) to read one section.',
     'inputSchema': _schema({'topic': {'type': 'string', 'maxLength': 64}})},
    {'name': 'browser_lease',
     'description': 'Hold browser control for a series of actions (input takes it automatically when free). '
                    'Release when done; expires after ttl_s idle. '
                    'Ex: {"action":"acquire","purpose":"Verify Workboard","ttl_s":60}.',
     'inputSchema': _schema({'action': {'type': 'string', 'enum': ['acquire', 'renew', 'release', 'status']},
                             'purpose': {'type': 'string', 'maxLength': 120},
                             'ttl_s': {'type': 'number', 'minimum': 5, 'maximum': 300}}, ['action']),
     'input_examples': [
         {'action': 'acquire', 'purpose': 'Verify /agents tab layout', 'ttl_s': 60},
         {'action': 'release'},
     ]},
    {'name': 'browser_wait',
     'description': 'Wait (at most timeout_s) for control, auth, download, engine, certificate or login events after '
                    '`since` (0: latest only). Ex: {"events":["login","auth"],"since":0,"timeout_s":30}.',
     'inputSchema': _schema({'events': {'type': 'array', 'items': {'type': 'string', 'enum': [
                                 'control', 'lease', 'auth', 'download', 'engine', 'login',
                                 'certificate']}},
                             'since': {'type': 'integer', 'minimum': 0},
                             'timeout_s': {'type': 'number', 'minimum': 0, 'maximum': 60}}),
     'input_examples': [
         {'events': ['login', 'auth'], 'since': 0, 'timeout_s': 30},
         {'events': ['download'], 'since': 12, 'timeout_s': 45},
     ]},
    {'name': 'browser_request_control',
     'description': 'Ask to use OM Browser for a short purpose. Joins the waiting list between agents or asks '
                    'the owner while they hold control. Returns at once; wait with browser_wait.',
     'inputSchema': _schema({'purpose': {'type': 'string', 'minLength': 1, 'maxLength': 120}}, ['purpose'])},
    {'name': 'browser_login',
     'description': 'Log in with a saved Password Manager account (Default, entry, or tab origin). Checks real '
                    'origin, fills, submits once, reports outcome; never retry. login_id: wait. '
                    'Ex: {"tab":"A1B2C3","task_label":"Sign in"}.',
     'inputSchema': _schema({'account': {'type': 'string', 'maxLength': 200},
                             'entry': {'type': 'string', 'pattern': '^e[0-9a-f]{16}$'},
                             'tab': {'type': 'string', 'maxLength': 64},
                             'task_label': {'type': 'string', 'maxLength': 120},
                             'login_id': {'type': 'string', 'maxLength': 64},
                             'wait_s': {'type': 'number', 'minimum': 0, 'maximum': 55}}),
     'input_examples': [
         {'tab': 'A1B2C3', 'task_label': 'Sign in to GitHub'},
         {'login_id': 'log_9f8e7d6c', 'wait_s': 30},
     ]},
    {'name': 'browser_cert_accept',
     'description': 'Your tab shows a certificate warning for a private (LAN) host: accept that exact certificate for '
                    'the Password Manager account whose origins hold the host, and open the page. Public hosts: never.',
     'inputSchema': _schema({'tab': {'type': 'string', 'maxLength': 64},
                             'account': {'type': 'string', 'maxLength': 200},
                             'task_label': {'type': 'string', 'maxLength': 120}}, ['tab'])},
    {'name': 'browser_desktop',
     'description': 'Browser private display: screenshot, windows, focus, key (ctrl+l), type (non-secret), '
                    'click/move/scroll at coordinates, clipboard_get/_set. '
                    'Ex: {"action":"key","keys":"ctrl+l"}.',
     'inputSchema': _schema({'action': {'type': 'string', 'enum': ['screenshot', 'windows', 'focus', 'key', 'type',
                                                                    'click', 'move', 'scroll', 'clipboard_get',
                                                                    'clipboard_set']},
                             'keys': {'type': 'string', 'maxLength': 64},
                             'text': {'type': 'string', 'maxLength': 4000},
                             'x': {'type': 'integer', 'minimum': 0}, 'y': {'type': 'integer', 'minimum': 0},
                             'button': {'type': 'string', 'enum': ['left', 'middle', 'right']},
                             'clicks': {'type': 'integer', 'minimum': 1, 'maximum': 3},
                             'direction': {'type': 'string', 'enum': ['up', 'down', 'left', 'right']},
                             'amount': {'type': 'integer', 'minimum': 1, 'maximum': 30},
                             'window': {'type': 'string', 'pattern': '^[0-9]{1,12}$'}}, ['action']),
     'input_examples': [
         {'action': 'key', 'keys': 'ctrl+l'},
         {'action': 'click', 'x': 640, 'y': 360, 'button': 'left'},
     ]},
    {'name': 'browser_cdp',
     'description': 'Send one raw Chrome DevTools Protocol command to a target id (or "browser"). Needs control.',
     'inputSchema': _schema({'target': {'type': 'string', 'maxLength': 64}, 'method': {'type': 'string', 'maxLength': 80},
                             'params': {'type': 'object'}, 'timeout_ms': {'type': 'integer', 'minimum': 1,
                                                                          'maximum': 120000}}, ['target', 'method'])},
    {'name': 'browser_extension',
     'description': 'Unpacked extension development: load (folder under ~/dev or ~/worktrees; re-applied after a browser '
                    'restart), reload, uninstall, list, logs (service worker), trigger_action, open_popup, open_options.',
     'inputSchema': _schema({'action': {'type': 'string', 'enum': ['load', 'reload', 'uninstall', 'list', 'logs',
                                                                    'trigger_action', 'open_popup', 'open_options']},
                             'path': {'type': 'string', 'maxLength': 1024},
                             'id': {'type': 'string', 'pattern': '^[a-p]{32}$'},
                             'tab_target_id': {'type': 'string', 'maxLength': 64},
                             'since': {'type': 'integer', 'minimum': 0},
                             'limit': {'type': 'integer', 'minimum': 1, 'maximum': 1000}}, ['action'])},
    {'name': 'browser_downloads',
     'description': 'Downloads in ~/Downloads/om-browser: list; wait for one to finish; verify a finished file\'s size '
                    'and sha256. List and wait can include the frame Chromium reported at download start.',
     'inputSchema': _schema({'action': {'type': 'string', 'enum': ['list', 'wait', 'verify']},
                             'guid': {'type': 'string', 'maxLength': 64},
                             'include_attribution': {'type': 'boolean'},
                             'path': {'type': 'string', 'maxLength': 1024},
                             'sha256': {'type': 'string', 'pattern': '^[0-9a-fA-F]{64}$'},
                             'size': {'type': 'integer', 'minimum': 0},
                             'timeout_s': {'type': 'number', 'minimum': 0, 'maximum': 120}}, ['action'])},
]
PHONE_TOOL = {
    'name': 'browser_phone',
    'description': 'Keyed Android Debug Bridge for the dev phone and phone, with VNC fallback on the phone. '
                   'Each phone has its own lease. Read the phone section of browser_guide.',
    'inputSchema': _schema({'action': {'type': 'string', 'enum': ['list', 'status', 'connect', 'screenshot',
                                                               'ui_text', 'tap', 'swipe', 'type', 'key', 'shell',
                                                               'install', 'launch', 'uninstall', 'setup_adb']},
                            'phone': {'type': 'string', 'enum': ['dev phone', 'phone']},
                            'route': {'type': 'string', 'enum': ['adb', 'vnc']},
                            'debugging_port': {'type': 'integer', 'minimum': 1024, 'maximum': 65535,
                                               'description': 'phone ADB connect fallback port from the main Wireless debugging screen.'},
                            'rearm_5555': {'type': 'boolean',
                                           'description': 'Compatibility field. An alternate phone ADB connection '
                                                          'automatically re-arms and verifies port 5555.'},
                            're_pair': {'type': 'boolean'},
                            **{field: {'type': 'integer', 'minimum': 0} for field in ('x', 'y', 'end_x', 'end_y')},
                            'text': {'type': 'string', 'maxLength': 4000},
                            'key': {'type': 'string', 'maxLength': 64},
                            'argv': {'type': 'array', 'minItems': 1, 'maxItems': 32,
                                     'items': {'type': 'string', 'maxLength': 4096}},
                            'path': {'type': 'string'}, 'package': {'type': 'string'}}, ['action']),
}
OM_TOOL_NAMES = frozenset(t['name'] for t in OM_TOOLS) | {PHONE_TOOL['name']}
#: While a warning, policy window (including its reload margin) or reconnect scan is pending, agents get none of the
#: engine tools that act on a page
#: as it is: any could click through the warning (its Proceed link, or typing thisisunsafe), as a backstop to the policy
#: that already forbids it. They may still look, leave or close the tab, or use browser_cert_accept on a private host.
CERT_BACKSTOP = frozenset(name for name, tool in ENGINE_TOOLS.items() if tool.kind == INPUT) - frozenset({
    'browser_tabs', 'browser_navigate', 'browser_navigate_back', 'browser_navigate_forward', 'browser_reload',
    'browser_handle_dialog'})
#: Desktop input that reaches whatever window and tab has focus.
CERT_BACKSTOP_DESKTOP = frozenset({'click', 'key', 'type', 'move', 'scroll', 'focus'})
#: The original method refusals remain; tools.cdp additionally refuses ALL agents' raw CDP on EVERY target while
#: ANY tab shows an interstitial (B1). CDP's indirect targets and delayed execution defeat a method-only backstop.
CERT_BACKSTOP_CDP = ('Runtime.', 'Input.', 'Debugger.', 'DOM.', 'DOMDebugger.', 'Page.setDocumentContent')

#: CE tools that still answer while the owner has stopped agents.
ALWAYS = frozenset({'browser_status', 'browser_guide', 'browser_wait', 'browser_request_control'})
#: CE tool actions Hermes does not get: extension development is a coding task in the owner's folders.
HERMES_REFUSED = {('browser_extension', a) for a in ('load', 'reload', 'uninstall', 'trigger_action', 'open_popup',
                                                    'open_options')}

# ---------- declared adapter scope (FA-6) ----------

#: Tools allowed when declared scope is 'none' (diagnostics and guide only).
SCOPE_NONE_ALLOWED = frozenset({'browser_status', 'browser_guide'})
#: Engine READ tools that still mutate browser/session state (refused in 'readonly').
READONLY_ENGINE_REFUSED = frozenset({'browser_console_clear', 'browser_network_clear'})
#: Read-only actions per multi-action CE tool when declared scope is 'readonly'.
READONLY_OM_ACTIONS = {
    'browser_lease': frozenset({'status'}),
    'browser_desktop': frozenset({'screenshot', 'windows'}),
    'browser_extension': frozenset({'list', 'logs'}),
    'browser_downloads': frozenset({'list', 'wait', 'verify'}),
    'browser_phone': frozenset({'list', 'status', 'screenshot', 'ui_text'}),
}
#: CE tools that are always read-only in 'readonly' scope.
READONLY_OM_ALWAYS = frozenset({'browser_status', 'browser_guide', 'browser_wait'})


def scope_refusal(scope: str, name: str, args: dict, tools: frozenset | None = None) -> str | None:
    """Return a refusal message when the session's effective scope or its seat's tool list blocks this call, else None."""
    if tools and name not in tools and name not in SCOPE_NONE_ALLOWED:
        return f'This worker may only use {", ".join(sorted(tools))}, not {name}.'
    if scope == 'full':
        return None
    if scope == 'none':
        if name in SCOPE_NONE_ALLOWED:
            return None
        return f'Declared browser scope ({scope}) refuses {name}.'
    if scope != 'readonly':
        return f'Declared browser scope ({scope}) refuses {name}.'
    if name in READONLY_OM_ALWAYS:
        return None
    if name in READONLY_OM_ACTIONS:
        action = args.get('action')
        if isinstance(action, str) and action in READONLY_OM_ACTIONS[name]:
            return None
        return f'Declared browser scope (readonly) refuses {name} action {action!r}.'
    if name == 'browser_cdp':
        method = args.get('method')
        if isinstance(method, str) and method in CDP_READS:
            return None
        return f'Declared browser scope (readonly) refuses browser_cdp method {method!r}.'
    if name in ENGINE_TOOLS:
        if name in READONLY_ENGINE_REFUSED:
            return f'Declared browser scope (readonly) refuses {name}.'
        kind, _ = classify(name, args)
        if kind == READ:
            return None
        return f'Declared browser scope (readonly) refuses input tool {name}.'
    # browser_login, browser_cert_accept,
    # browser_request_control or any unknown tool.
    return f'Declared browser scope (readonly) refuses {name}.'


def tool_visible_in_scope(scope: str, name: str) -> bool:
    """Whether a tool should be advertised in tools/list for this session's effective declared scope."""
    if scope == 'full':
        return True
    if scope != 'readonly':
        return False
    if name in READONLY_OM_ALWAYS or name in READONLY_OM_ACTIONS or name in ('browser_cdp', 'browser_tabs'):
        return True
    if name in ENGINE_TOOLS:
        return ENGINE_TOOLS[name].kind == READ and name not in READONLY_ENGINE_REFUSED
    return False


# ---------- browser_guide topic index (HQ-3) ----------

_GUIDE_HEADING = re.compile(r'^##\s+(.+?)\s*$', re.M)
_GUIDE_SLUGS = {
    'etiquette': ('etiquette', ()),
    'the snapshot/ref workflow': ('snapshot', ('workflow', 'refs')),
    'control, takeover and stale views': ('control', ('takeover', 'stale', 'stale_view', 'epoch')),
    'asking for the browser and waiting your turn': ('waiting', ('request-control', 'request_control', 'lease', 'asking')),
    'dialogs': ('dialogs', ('dialog',)),
    'extensions under development': ('extensions', ('extension',)),
    'downloads and uploads': ('downloads', ('uploads', 'upload', 'download')),
    'the desktop': ('desktop', ()),
    'phones and android apps': ('phones', ('phone', 'android', 'fold', PHONE_ID)),
    'raw cdp': ('cdp', ('raw-cdp',)),
    'cookies, storage and file pages': ('cookies', ('storage', 'file', 'files')),
    'logins, 2fa and masking': ('logins', ('login', '2fa', 'auth', 'masking', 'certificates', 'certs')),
    'limits': ('limits', ()),
}


def _slug_of(heading: str) -> tuple[str, tuple[str, ...]]:
    key = heading.strip().lower()
    if key in _GUIDE_SLUGS:
        return _GUIDE_SLUGS[key]
    slug = re.sub(r'[^a-z0-9]+', '-', key).strip('-') or 'section'
    return slug, ()


def guide_sections(text: str) -> tuple[str, list[dict]]:
    """Split guide markdown into (intro, [{slug, aliases, title, body}, ...])."""
    matches = list(_GUIDE_HEADING.finditer(text))
    if not matches:
        return text.strip(), []
    intro = text[:matches[0].start()].strip()
    sections = []
    for index, match in enumerate(matches):
        title = match.group(1).strip()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        body = text[match.start():end].strip()
        slug, aliases = _slug_of(title)
        sections.append({'slug': slug, 'aliases': aliases, 'title': title, 'body': body})
    return intro, sections


def guide_index(text: str) -> str:
    """Compact <=1.5 KB topic index for browser_guide with no topic argument."""
    _, sections = guide_sections(text)
    if not sections:
        return text
    lines = [
        '# OM Browser guide (index)',
        '',
        'Shared Chromium (`om-browser`). Call `browser_guide {"topic": "<slug>"}` for a section, or `{"topic": "all"}` for the full guide.',
        '',
        'Topics:',
    ]
    for sec in sections:
        lines.append(f"- `{sec['slug']}` — {sec['title']}")
    return '\n'.join(lines) + '\n'


def render_guide(text: str, topic: str | None = None) -> str:
    """Return the compact topic index (topic omitted), full guide ('all'), or one matching section."""
    import om_settings
    text = om_settings.render_policy_identity(text)
    if topic is None or not topic.strip():
        return guide_index(text)
    norm = topic.strip().lower()
    if norm == 'all':
        return text
    _, sections = guide_sections(text)
    for sec in sections:
        if norm == sec['slug'] or norm in sec['aliases'] or norm == sec['title'].lower():
            return '# OM Browser guide — ' + sec['title'] + '\n\n' + sec['body'] + '\n'
    slugs = ', '.join(sec['slug'] for sec in sections)
    raise ValueError(f'Unknown browser_guide topic {topic!r}. Available topics: {slugs}, all.')
