"""The new page template, top bar and date picker (renovation S0, #774, for #578), mocked.

The template under pages/renovation/ loads the carried files and the site adapter in order, with the sprite as the first child
of body. It has no inline style or script, calls kitOn(root) once, takes touch from matchMedia('(pointer: coarse)') and carries
no native date input. The main site serves /renovation/kit with the ordinary same-origin script policy. The test fixture is
unreachable in production. Every markup-parsing API but one audited function is banned in the template and site adapter.
The offline Chromium proof (tests/ui/s0.mjs) covers fixture opt-in, asset loading, the date picker at all nine screens in every
state (the carried alignment and layout rules and the C7 assertions), and escaping and validation per helper argument.

The bar's three links are fixed local paths set after the carried bar is rendered, and each is a page the main site serves. The
proof measures the bar at 40 px, and a changed bar of 41 px fails.

A mocked page is not evidence that the live site serves it. The offline proof measures the natural top bar at
the D80 sizes.
"""
import asyncio
import json
import os
import pathlib
import re
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import support  # noqa: F401
from support import ROOT
import test_browser_ui as tbu
from ce_browser_ui import server, settings as ui_settings, web
import ce_browser_instances as instances
from test_browser_ui_layout import chromium_reason

PAGES = ROOT / 'kit/browser/ui/pages'
RENOVATION = PAGES / 'renovation'
STATIC = ROOT / 'kit/browser/ui/static'
TEMPLATE = (RENOVATION / 'site.html').read_text()
ROUTE = '/renovation/kit'
ADAPTER = STATIC / 'ce-site.js'
SITE_SCRIPT = ADAPTER.read_text()
ASSETS = ('ce-font.css', 'ce-ui.css', 'ce-ui.js', ADAPTER.name)
#: A blank inline icon that is not the stub Assets.page swaps for the legacy icons: no apple-touch-icon request, no other file.
BLANK_ICON = 'data:image/svg+xml,%3Csvg%20xmlns%3D%22http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg%22%2F%3E'
#: Every API that turns a string into elements. The template has exactly one place that does, the audited function `nodes`.
BANNED_SINKS = ('innerHTML', 'outerHTML', 'insertAdjacentHTML', 'createContextualFragment', 'DOMParser', 'document.write')
AUDITED_SINK = 'holder.innerHTML = markup;'
TOP_BAR_ROUTES = {'Work': '/', 'Browser': '/browser', 'Phone': '/phone'}
OLD_PAGES: set[str] = set()
RENOVATION_ROUTES = {
    ROUTE: 'kit-date.html',  # S0
    '/': 'dashboard.html',  # B
    '/agents': 'agents.html',  # A
    '/previews': 'previews.html',  # V
    '/usage': 'usage.html',  # U
    '/system': 'system.html',  # Y
    '/system/forge': 'system.html',
    '/system/ce-edge': 'system.html',
    '/system/laptop-1': 'system.html',
    '/system/laptop-2': 'system.html',
    '/system/phone': 'system.html',
    '/system/machine': 'machine.html',
    '/releases': 'releases.html',  # P
    '/steps': 'steps.html',  # P
    '/browser': 'browser.html',
    **dict.fromkeys(('/phone', '/phone/device', '/phone/dev-phone'), 'phone.html'),
    '/files': 'files.html',  # S
    **dict.fromkeys(('/passwords', '/passwords/sign-ins', '/passwords/to-save',
                    '/passwords/vault', '/passwords/certificates', '/passwords/default'), 'passwords.html'),
}
RENOVATION_ADAPTERS = (
    'ce-site.js', 'ce-dashboard.js', 'ce-agent-map.js', 'ce-agents.js',
    'ce-previews.js', 'ce-usage.js', 'ce-work-read.js', 'ce-work-pages.js',
    'ce-releases.js', 'ce-steps.js', 'ce-browser.js', 'ce-files.js', 'ce-passwords.js',
    'ce-phone.js', 'ce-phone-link.js',
)
RENOVATION_DYNAMIC_PAGES = {'step-detail.html'}


class TemplateSourceTests(unittest.TestCase):
    def test_the_template_is_nested_so_the_old_page_guard_still_sees_only_old_pages(self):
        self.assertEqual({p.name for p in PAGES.glob('*.html')}, OLD_PAGES)
        self.assertEqual({p.name for p in RENOVATION.iterdir()},
                         {*RENOVATION_ROUTES.values(), *RENOVATION_DYNAMIC_PAGES, 'not-found.html', 'site.html'})

    def test_retired_secondary_pages_have_no_module_imports_or_legacy_layout_rules(self):
        old_modules = ('files.js', 'passwords.js', 'certs.js', 'boot.js')
        self.assertFalse((PAGES / 'index.html').exists(), 'legacy index.html is retired')
        for module in old_modules:
            self.assertFalse((STATIC / module).exists(), module)
        for path in STATIC.glob('*.js'):
            text = path.read_text()
            for module in old_modules:
                self.assertNotRegex(text, r"""['"]\./""" + re.escape(module) + r"""(?:\?|['"])""", path.name)
        ui = (STATIC / 'ui.css').read_text()
        self.assertNotRegex(ui, r'\.page-(?:files|passwords)\b|\.notfound-(?:main|path)\b|\.panel-page-(?:head|meta)\b')
        self.assertNotRegex(ui, r'\.panel-(?:refresh|caption|divider)\b')
        self.assertNotRegex(ui, r'\.pm-(?:sync(?:-[\w-]+)?|table|offers-table|wait-until|icon-btn|tip-[\w-]+)\b')
        passwords = (STATIC / 'ce-passwords.js').read_text()
        self.assertNotRegex(passwords, r'\b(?:mountParent|offersList|certTabsList)\b')
        self.assertNotIn('type="search"', (RENOVATION / 'passwords.html').read_text())

    def test_it_loads_the_template_assets_in_order_and_the_sprite_is_the_first_child_of_body(self):
        refs = re.findall(r'<link rel="stylesheet" href="\{\{static\}\}app/([^"]+)">|<script src="\{\{static\}\}app/([^"]+)">', TEMPLATE)
        self.assertEqual([a or b for a, b in refs], list(ASSETS))
        self.assertEqual(re.findall(r'<(?:link|script|img|iframe|source|object|embed)\b[^>]*(?:href|src)="([^"]+)"', TEMPLATE),
                         [BLANK_ICON, *('{{static}}app/' + name for name in ASSETS)])
        self.assertRegex(TEMPLATE, r'<body>\n\{\{sprite\}\}\n<div class="vp" data-page-root>')
        for name in ('theme.css', 'ui.css', 'om.css'):
            self.assertNotIn(f'app/{name}"', TEMPLATE)
        self.assertEqual(TEMPLATE.count('<div class="vp" data-page-root>'), 1)

    def test_no_inline_style_or_script(self):
        for path in RENOVATION.iterdir():
            text = path.read_text()
            self.assertNotRegex(text, r'<style\b', path.name)
            self.assertNotRegex(text, r'\sstyle=', path.name)
            for script in re.findall(r'<script\b[^>]*>.*?</script>', text, re.S):
                self.assertRegex(script, r'^<script src="[^"]+"></script>$', path.name)
        self.assertNotIn('{{', SITE_SCRIPT)
        self.assertEqual(len(re.findall(r'<script\b', TEMPLATE)), 2)

    def test_the_kit_is_bound_once_the_pointer_comes_from_the_device_and_there_is_no_native_date_input(self):
        script = SITE_SCRIPT
        self.assertEqual(len(re.findall(r'kitOn\(', script)), 1)
        self.assertEqual(len(re.findall(r'tooltipOn\(', script)), 1)
        self.assertIn("matchMedia('(pointer: coarse)')", script)
        self.assertIn("addEventListener('change', touch)", script)
        # D92 measures whether the status text itself overflows, never the viewport width.
        status_clip = "span.scrollWidth > span.clientWidth + 1 && getComputedStyle(span).textOverflow === 'ellipsis'"
        self.assertIn(status_clip, script)
        self.assertNotRegex(script.replace(status_clip, '', 1), r'innerWidth|\.clientWidth|matchMedia\(.\(max-width')
        for path in RENOVATION.iterdir():
            self.assertNotRegex(path.read_text(), r'type=["\']?date', path.name)
        self.assertIn("native.remove()", script)

    def test_template_browser_delegates_tooltips_to_site_renderer_and_retires_legacy_index(self):
        browser_js = (STATIC / 'ce-browser.js').read_text()
        viewer_js = (STATIC / 'viewer.js').read_text()
        self.assertNotIn('id="bar-tip"', browser_js)
        self.assertNotIn('touchTips(', browser_js)
        self.assertIn('function followTip(button) {\n    if (kitPage) { return; }', viewer_js)
        self.assertFalse((PAGES / 'index.html').exists())

    def test_one_audited_markup_sink_and_no_other_markup_parsing_api(self):
        adapters = (*RENOVATION_ADAPTERS, 'ce-system.js')
        for path in (*sorted(RENOVATION.iterdir()), *(STATIC / name for name in adapters)):
            text = path.read_text()
            for api in BANNED_SINKS:
                allowed = 1 if (path.name, api) == ('ce-site.js', 'innerHTML') else 0
                self.assertEqual(text.count(api), allowed, f'{path.name}: {api}')
        self.assertEqual(SITE_SCRIPT.count(AUDITED_SINK), 1)
        self.assertNotRegex(SITE_SCRIPT, r'\bC\.esc\(')
        self.assertIn('const { nodes } = window.CESite = Object.freeze({\n    nodes(markup) {', SITE_SCRIPT)
        # every call of a markup helper goes through `nodes` or is an argument builder
        script = SITE_SCRIPT
        for helper in ('C.topBar(', 'C.datePicker(', 'C.dateCal(', 'C.sg('):
            for line in [l for l in script.splitlines() if helper in l]:
                self.assertIn('nodes(', line, line.strip())

    def test_the_top_bars_links_are_fixed_paths_set_on_the_rendered_bar(self):
        script = SITE_SCRIPT
        routes = re.search(r'const ROUTES = (\{[^}]*\});', script).group(1)
        self.assertEqual(dict(re.findall(r"(\w+): '(/[a-z]*)'", routes)), TOP_BAR_ROUTES)
        self.assertIn("for (const link of bar.querySelectorAll('.utb-nav .utb-link')) route(link, routes);", script)
        self.assertIn("link.setAttribute('href', ROUTES[label]);", script)
        self.assertLess(script.index('const bar = nodes(C.topBar(args))'), script.index("route(link, routes);"))

    def test_the_proof_checks_the_bar_height_and_its_negative_control(self):
        proof = (ROOT / 'tests/ui/s0.mjs').read_text()
        self.assertIn('heightFault(natural, want)', proof)
        self.assertIn('report.extraRowCaught = true', proof)
        self.assertIn('if (faults.length) {', proof)
        self.assertIn('process.exit(1)', proof)

    def test_the_fixture_has_no_code_in_the_production_path(self):
        for text in (TEMPLATE, SITE_SCRIPT, (RENOVATION / 'kit-date.html').read_text(), pathlib.Path(server.__file__).read_text()):
            self.assertNotRegex(text, r'fixture|CE_UI_V3', 'a production file knows the fixture')


    def test_the_route_is_free_and_only_on_the_main_site(self):
        main_templates = {route: page for route, page in server.MAIN_ROUTES.items() if page.startswith('renovation/')}
        taken = (set(server.PAGES) - {'/'}) | (set(server.MAIN_ROUTES) - set(main_templates)) | set(server.MAIN_LEGACY_REDIRECTS)
        taken |= {path for _, path in server.API}
        self.assertEqual(
            {**server.RENOVATION_ROUTES, **main_templates},
            {route: 'renovation/' + name for route, name in RENOVATION_ROUTES.items()},
        )
        self.assertTrue(taken.isdisjoint(RENOVATION_ROUTES))
        self.assertFalse(any(route.startswith('/renovation') for route in taken))


class RouteTests(tbu.Harness):
    async def fetch(self, **kw):
        return await self.call('GET', ROUTE, **kw)

    async def test_the_page_is_served_through_the_ordinary_page_boundary(self):
        status, headers, body = await self.fetch()
        self.assertEqual(status, 200)
        self.assertEqual(headers['content-type'], ['text/html; charset=utf-8'])
        cookie = headers['set-cookie'][0].split(';')[0]
        csrf = re.search(rb'name="ce-csrf" content="([^"]+)"', body).group(1).decode()
        status, headers, again = await self.fetch(cookie=cookie)
        self.assertEqual((status, 'set-cookie' in headers), (200, False))
        self.assertIn(f'content="{csrf}"'.encode(), again)
        for kw, want in (({'login': None}, 403), ({'host': 'other.example.com'}, 403),
                         ({'headers': (('Sec-Fetch-Site', 'cross-site'), ('Sec-Fetch-Dest', 'image'))}, 403)):
            with self.subTest(kw=kw):
                self.assertEqual((await self.fetch(**kw))[0], want)
        self.assertEqual((await self.call('POST', ROUTE, cookie=cookie))[0], 405)
        reader, writer = await asyncio.open_unix_connection(str(self.sock_path))
        try:
            writer.write(tbu.request_bytes('HEAD', ROUTE, cookie=cookie))
            head = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), 5)
            self.assertTrue(head.startswith(b'HTTP/1.1 200'))
        finally:
            writer.close()

    async def test_the_page_uses_the_ordinary_same_origin_script_policy(self):
        _, headers, body = await self.fetch()
        csp = headers['content-security-policy'][0]
        self.assertNotRegex(body, rb'<script\b(?! src=)')
        self.assertEqual(
            csp,
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; "
            f"connect-src 'self' wss://{tbu.HOST}; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
        self.assertNotIn('unsafe', csp)
        self.assertEqual(headers['cache-control'], ['no-store'])
        self.assertEqual(headers['x-frame-options'], ['DENY'])
    async def test_slice_s_documents_use_the_shared_template_and_no_legacy_styles_or_inline_policy(self):
        cases = [('/browser', 200, 'ce-browser.js'), ('/files', 200, 'ce-files.js'), ('/passwords/sign-ins', 200, 'ce-passwords.js'),
                 ('/this-page-is-missing', 404, None)]
        for path, expected, adapter in cases:
            with self.subTest(path=path):
                status, headers, body = await self.call('GET', path, headers=(('Sec-Fetch-Dest', 'document'),))
                self.assertEqual(status, expected)
                self.assertRegex(body, rb'<head>[\s\S]*?<link rel="stylesheet" href="[^"]+/ce-font\.css">\s*'
                                       rb'<link rel="stylesheet" href="[^"]+/ce-ui\.css">[\s\S]*?</head>')
                self.assertNotRegex(body, rb'<style\b|style=|/app/(?:ui|theme|om-first)\.css')
                self.assertIn("script-src 'self'; style-src 'self';", headers['content-security-policy'][0])
                self.assertEqual(b'type="module"' in body, adapter is not None)
                if adapter:
                    self.assertIn(f'/app/{adapter}"'.encode(), body)
                else:
                    self.assertNotIn('set-cookie', headers)
                    self.assertIn(b'<code class="notfound-path">/this-page-is-missing</code>', body)

    async def test_the_page_is_the_template_with_the_sprite_and_the_carried_files_served_byte_for_byte(self):
        _, _, body = await self.fetch()
        text = body.decode()
        self.assertNotIn('{{', text)
        digest = re.search(r'/static/([0-9a-f]{16})/app/ce-ui\.css', text).group(1)
        refs = re.findall(r'(?:href|src)="(/static/[^"]+)"', text)
        self.assertEqual([r.rsplit('/', 1)[1] for r in refs], list(ASSETS))
        self.assertEqual(len(refs), len(ASSETS))
        self.assertNotIn('apple-touch-icon', text)
        self.assertEqual(re.findall(r'<link rel="icon"[^>]*>', text), [f'<link rel="icon" href="{BLANK_ICON}">'])
        self.assertNotIn('icon-180', text)
        for name in ASSETS:
            status, headers, data = await self.call('GET', f'/static/{digest}/app/{name}', headers=(('Sec-Fetch-Site', 'same-origin'),))
            self.assertEqual(status, 200, name)
            self.assertEqual(data, (STATIC / name).read_bytes(), name)
        sprite = (STATIC / 'ce-icons.svg').read_text().strip()
        self.assertTrue(text.split('<body>\n', 1)[1].startswith(
            sprite.replace('<svg hidden="" aria-hidden="true">', '<svg hidden="" aria-hidden="true" display="none">', 1)))
        self.assertIn('<div class="vp" data-page-root>\n<div class="page">\n<main class="dash"', text)
        self.assertNotRegex(text, r'\sstyle=|<style')
        self.assertEqual(text.count('<div data-ce-mount="datePicker"'), 7)

    async def test_a_fixture_request_changes_nothing_in_production(self):
        _, _, plain = await self.fetch()
        spoof = (('X-Fixture', 'v3.2.1'), ('X-CE-Fixture-Mode', 'test'), ('X-CE-Fixture', 'v3.2.1'))
        for mode in ('', 'test', 'dev-preview'):
            with patch.dict(os.environ, {'CE_UI_V3_FIXTURE_MODE': mode}):
                for path in (ROUTE + '?fixture=v3.2.1', ROUTE):
                    with self.subTest(mode=mode, path=path):
                        status, _, body = await self.call('GET', path, headers=spoof)
                        self.assertEqual(status, 200)
                        # the same page; only the session's own token differs
                        scrub = lambda b: re.sub(rb'content="[^"]+"', b'content=""', b)
                        self.assertEqual(scrub(body), scrub(plain))
        for path in ('/api/fixture', '/harness/kit', '/fixtures/frames/work-1440x900.png'):
            self.assertIn((await self.call('GET', path + '?fixture=v3.2.1', headers=spoof))[0], (403, 404), path)

    async def test_the_workboards_own_read_answers_the_top_bar_as_the_adapter_asks(self):
        rows = [{'node': 'a', 'status': 'working'}, {'node': 'b', 'status': 'idle'}, {'node': 'c', 'status': 'working'}]
        self.facade.om_now = AsyncMock(return_value={'work': [], 'releases': [], 'agents': rows, 'steps': [], 'build': []})
        cookie, csrf = await self.session()
        status, _, doc = await self.api('GET', '/api/om?view=now', cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        self.assertEqual(sum(1 for a in doc['board']['agents'] if a['status'] == 'working'), 2)
        self.assertEqual((await self.call('GET', '/api/om?view=now', cookie=cookie))[0], 403)
        script = SITE_SCRIPT
        self.assertIn("'/api/om?view=now'", script)
        self.assertIn("'X-CE-CSRF': csrf", script)
        self.assertIn('extractBoardWorkState(payload, null, Date.now())', script)


    async def test_the_top_bars_links_are_pages_the_main_site_serves(self):
        main_cfg = dict(tbu.SETTINGS, names=['dev.example.com'])
        app = server.App(self.facade, main_cfg, instance=instances.MAIN)

        async def get(path):
            writer = SimpleNamespace(write=Mock(), drain=AsyncMock())
            request = web.Request('GET', path, {}, b'')
            request.origin = ui_settings.UNIFIED_MAIN_ORIGIN
            status = await app.route(request, writer, main_cfg, tbu.LOGIN)
            return status, b''.join(call.args[0] for call in writer.write.call_args_list)

        for label, path in TOP_BAR_ROUTES.items():
            with self.subTest(label=label, path=path):
                status, sent = await get(path)
                self.assertEqual(status, 200)
        self.assertTrue({'/', '/browser', '/phone'} <= (set(server.MAIN_ROUTES) | set(server.RENOVATION_ROUTES)))

class WorkboardTimeoutTests(unittest.TestCase):
    def test_workboard_timeout_reports_both_output_streams_and_last_step(self):
        timeout = subprocess.TimeoutExpired(
            'node', 180, output=b'fixture stdout\n', stderr=b'fixture stderr\n411x793 /previews: popup ready\n',
        )
        proof = ChromiumProofTests('test_workboard_tabs_match_one_snapshot_on_all_routes')
        with patch(__name__ + '.chromium_reason', return_value=(ROOT, None)), \
                patch('subprocess.run', side_effect=timeout):
            with self.assertRaisesRegex(AssertionError, r'(?s)180.*fixture stdout.*fixture stderr.*411x793 /previews: popup ready'):
                proof.test_workboard_tabs_match_one_snapshot_on_all_routes()


@unittest.skipUnless(chromium_reason()[0] is not None, chromium_reason()[1] or '')
class ChromiumProofTests(unittest.TestCase):
    def test_workboard_tabs_match_one_snapshot_on_all_routes(self):
        modules_dir, _ = chromium_reason()
        env = dict(os.environ, MODULES=str(modules_dir), CE_UI_V3_FIXTURE_MODE='test')
        try:
            proc = subprocess.run(['node', 'tests/ui/tooltip-runtime.mjs', 'workboard-tabs'],
                                  cwd=ROOT, env=env, capture_output=True, text=True, timeout=180)
        except subprocess.TimeoutExpired as error:
            # TimeoutExpired carries bytes even with text=True.
            stdout = (error.stdout or b'').decode(errors='replace')
            stderr = (error.stderr or b'').decode(errors='replace')
            self.fail(f'Workboard tabs timed out after {error.timeout}s\nstdout:\n{stdout}\nstderr:\n{stderr}')
        self.assertEqual(proc.returncode, 0, proc.stdout[-3000:] + proc.stderr[-3000:])

    def test_the_offline_proof_checks_top_bar_height(self):
        modules_dir, _ = chromium_reason()
        env = dict(os.environ, MODULES=str(modules_dir), CE_UI_V3_FIXTURE_MODE='test')
        proc = subprocess.run(['node', 'tests/ui/s0.mjs', 'proof'], cwd=ROOT, env=env, capture_output=True, text=True, timeout=600)
        self.assertEqual(proc.returncode, 0, proc.stdout[-3000:] + proc.stderr[-2000:])
        report = json.loads(proc.stdout[:proc.stdout.index('\n}\n') + 2])
        self.assertEqual(report['fixtureSwitch']['trusted'], 200)
        self.assertEqual(report['componentMount'], {'readyBeforeDraw': None, 'draws': '1', 'glyphs': 1, 'inertText': True})
        self.assertEqual(sorted(report['screens']), ['1024x768', '1440x900', '1920x1080', '2560x1440', '3440x1440',
                                                    '390x844', '411x793', '750x665', '768x1024'])
        self.assertEqual(report['layout']['frames'], 9)
        self.assertTrue(report['extraRowCaught'])

    def test_shared_tooltip_runtime_covers_workboard_producers_touch_hold_and_browser(self):
        modules_dir, _ = chromium_reason()
        env = dict(os.environ, MODULES=str(modules_dir), CE_UI_V3_FIXTURE_MODE='test')
        proc = subprocess.run(['node', 'tests/ui/tooltip-runtime.mjs'], cwd=ROOT, env=env, capture_output=True, text=True, timeout=180)
        self.assertEqual(proc.returncode, 0, proc.stdout[-3000:] + proc.stderr[-2000:])
        report = json.loads(proc.stdout)
        self.assertTrue(report['dashboard']['clamped'])
        self.assertTrue(report['dashboard']['tableAccessible'])
        self.assertRegex(report['dashboard']['wantTip'], r'\d+ shipped, 0 awaiting publication · .* · today$')
        self.assertTrue(report['releases']['tableAccessible'])
        self.assertIn('dev installs: no data', report['releases']['wantTip'])
        self.assertRegex(report['releases']['todayTip'], r'\d+ shipped, 0 awaiting publication · .* · today$')
        self.assertTrue(report['dashboardTouchChart']['touchTap'])
        self.assertTrue(report['releasesTouchChart']['touchTap'])
        self.assertEqual(report['clippedBarStatus']['clipped'], 'Desktop connected since 15:58, with the current document open')
        self.assertTrue(report['clippedBarStatus']['unclipped'])
        self.assertTrue(report['steps']['wantTip'])
        self.assertIn(report['steps']['wantTip'], report['steps']['keyboardTimelineTip'])
        self.assertTrue(report['agents']['silentTip'].startswith('Silent:'))
        self.assertTrue(report['agents']['fbTip'].startswith('Fallback route:'))
        self.assertIn('Analyst Updated Route', report['agents']['liveUpdatedTip'])
        self.assertTrue(report['agents']['multiRootOk'])
        self.assertGreaterEqual(report['agentsZoom']['scale'], 1.9)
        self.assertEqual(report['previewsWide']['750']['penClicks'], 1)
        self.assertEqual(report['previewsWide']['750']['touchClicks'], 1)
        self.assertTrue(report['previews']['escapedHoldHidden'])
        self.assertTrue(report['previews']['resizedHoldHidden'])
        self.assertEqual(report['previews']['touchHold']['clicks'], 0)
        self.assertEqual(report['previews']['penHold']['clicks'], 0)
        self.assertTrue(report['previews']['compatOk'])
        self.assertTrue(report['browserWide']['attrsOk'])
        self.assertTrue(report['browserWide']['quickFillOk'])
        self.assertTrue(report['browser']['singleRenderer'])
        self.assertEqual(report['browser']['controlMoreTouchHold'], 'More control actions')
        self.assertEqual(report['browser']['widePasswordsPenClicks'], 1)
        self.assertEqual(report['browserCompact']['moreHoldText'], 'More')
        self.assertEqual(report['browserCompact']['waitsTip'], 'Passwords drawer, 2 sign-ins')


@unittest.skipUnless(chromium_reason()[0] is not None, chromium_reason()[1] or '')
class SliceSChromiumTests(unittest.TestCase):
    def check_mode(self, mode):
        modules_dir, _ = chromium_reason()
        env = dict(os.environ, MODULES=str(modules_dir), CE_UI_V3_FIXTURE_MODE='test')
        proc = subprocess.run(['node', 'tests/ui/slice-s.mjs', mode], cwd=ROOT, env=env,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_files_layout_at_nine_viewports(self):
        self.check_mode('files')

    def test_passwords_layout_at_nine_viewports(self):
        self.check_mode('passwords')

    def test_not_found_layout_at_nine_viewports(self):
        self.check_mode('missing')

    def test_browser_layout_at_nine_viewports(self):
        self.check_mode('browser')

    def test_files_preserve_list_refresh_show_all_download_and_upload(self):
        self.check_mode('file-actions')

    def test_passwords_submit_sign_in_and_change_sections_without_a_reload(self):
        self.check_mode('password-actions')

    def test_populated_passwords_tables_keep_actions_reachable_on_the_fold_cover(self):
        self.check_mode('password-tables')

    def test_passwords_poll_preserves_the_sign_in_field_and_tab_focus(self):
        self.check_mode('password-poll')

    def test_browser_controls_and_files_drawer_work_on_the_template(self):
        self.check_mode('browser-actions')

    def test_browser_has_one_connecting_state_before_the_controller_replies(self):
        self.check_mode('browser-connecting')

    def test_browser_reports_rfb_connected_before_the_controller_replies(self):
        self.check_mode('browser-rfb-first')

    def test_browser_reports_rfb_failure_before_the_controller_replies(self):
        self.check_mode('browser-rfb-fails-first')

    def test_browser_shows_connecting_until_manual_reconnect_succeeds_before_the_controller_replies(self):
        self.check_mode('browser-reconnect-succeeds')

    def test_browser_shows_connecting_until_manual_reconnect_fails_before_the_controller_replies(self):
        self.check_mode('browser-reconnect-fails')

    def test_browser_place_switch_is_keyboard_accessible_on_the_fold_cover(self):
        self.check_mode('mobile-navigation')

    def test_files_first_paint_waits_for_the_template_stylesheet(self):
        self.check_mode('files-first-paint')

    def test_passwords_first_paint_waits_for_the_template_stylesheet(self):
        self.check_mode('passwords-first-paint')

    def test_not_found_first_paint_waits_for_the_template_stylesheet(self):
        self.check_mode('missing-first-paint')

    def test_browser_first_paint_waits_for_the_template_stylesheet(self):
        self.check_mode('browser-first-paint')

    def test_phone_layout_alignment_and_link_panel_at_nine_viewports(self):
        self.check_mode('phone')

    def test_phone_first_paint_waits_for_the_phone_stylesheet(self):
        self.check_mode('phone-first-paint')


    def test_phone_picture_layout_at_four_screens(self):
        self.check_mode('phone-surface')

    def test_file_arrived_state(self):
        self.check_mode('file-arrived')

    def test_vault_state(self):
        self.check_mode('vault-state')

    def test_files_downloads_evidence_layout(self):
        self.check_mode('files-evidence')


    def test_browser_takeover_and_quickfill_states(self):
        self.check_mode('browser-states')

    def test_passwords_uses_platform_marks_and_keeps_the_code_above_the_keyboard(self):
        self.check_mode('password-fidelity')

    def test_passwords_sign_ins_waits_only_and_vault_removal_gate_states(self):
        self.check_mode('passwords-states')


if __name__ == '__main__':
    unittest.main()
