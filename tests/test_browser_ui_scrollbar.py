"""The ★98 kit overlay, system fallbacks, and copy feedback on OM Browser's private UI.

Mocked source checks cover the generated native fallback and the shared kit.
Offline Chromium exercises rest, scroll, gutter expansion, arrows, dragging,
keyboard navigation, touch, forced colours, reduced motion and served pages.
"""
import json
import pathlib
import re
import subprocess
import tempfile
import unittest

import support  # noqa: F401  (kit/lib on the path; owner guard)
from support import ROOT
import om_browser_instances as instances
from om_browser_ui.server import Assets
from test_browser_engine_suite import NODE, engine_modules, node_major
from test_browser_ui_theme import SUPPORTS_BRANCH, SUPPORTS_FALLBACK, Mock, resolve, sheet

STATIC = ROOT / 'kit/browser/ui/static'
VENDOR = ROOT / 'vendor/j3w1-theme'
CHROMIUM = pathlib.Path('/usr/lib/chromium/chromium')
TRACK, THUMB, HOVER, REST = '#000000', '#c81a1a', '#9e231f', '#531310'
CONTRACT = {'color-scheme': 'dark'}
#: The provider marks' own colours (D22) in carried om-ui.css: Claude #d97757, OpenAI #ffffff, Antigravity #3186ff.
PROVIDER_MARKS = ('#d97757', '#ffffff', '#3186ff')
OVERLAY_VIEW = '[data-j3-scroll="overlay"]'
OVERLAY_WEBKIT = (f'{OVERLAY_VIEW}::-webkit-scrollbar,'
                  f'\n  html{OVERLAY_VIEW} :not(input, select)::-webkit-scrollbar')



def declarations(rule):
    return {prop: resolve(value) for prop, value in rule.declarations if not prop.startswith('--')}


class ScrollbarContractTests(unittest.TestCase):
    def setUp(self):
        self.text, self.rules, _, _, self.root, self.custom = sheet()

    def rule(self, selectors, media=None):
        found = [r for r in self.rules if r.selectors == tuple(selectors) and r.media == media]
        self.assertEqual(len(found), 1, f'{selectors} in {media}')
        return found[0]

    def test_the_pinned_component_and_roles_are_the_upstream_values(self):
        lock = json.loads((ROOT / 'theme.lock.json').read_text())
        revision = 'cd721dafa43f6de05abd8b81803216022eb70bea'
        self.assertEqual((lock['ref'], lock['revision']), (revision, revision))
        self.assertIn('scrollbar', lock['components'])
        self.assertIn('exports/components/scrollbar.json', lock['exports'])
        component = json.loads((VENDOR / 'exports/components/scrollbar.json').read_text())
        self.assertEqual({k: component['tokens'][k]['value'] for k in ('track.bg', 'thumb.bg', 'thumb.hover-bg')},
                         {'track.bg': TRACK, 'thumb.bg': THUMB, 'thumb.hover-bg': HOVER})
        self.assertEqual(component['states'], ['default', 'hover', 'active', 'focus-visible'])
        for role, value in (('track', TRACK), ('thumb', THUMB), ('thumb-hover', HOVER)):
            self.assertEqual(self.custom['--color-interaction-scrollbar-' + role], value)
        self.assertEqual(self.custom['--color-interaction-selection-bg'], REST)
        self.assertEqual(self.custom['--radius-pill'], '999px')

    def test_the_page_and_every_scroll_container_carry_the_contract(self):
        self.assertEqual(declarations(self.rule(['html', '*'])), CONTRACT)
        for markup, target in (('<div class="x"><p>a</p></div>', '.x'), ('<pre>a</pre>', 'pre'), ('<textarea></textarea>', 'textarea'),
                               ('<div class="probe-raw">a</div>', '.probe-raw'), ('<div class="wb-vers">a</div>', '.wb-vers')):
            with self.subTest(target):
                m = Mock(markup, {})
                styles = m.styles(m.find(target), None)
                self.assertEqual(styles.get('color-scheme'), 'dark')
                self.assertNotIn('scrollbar-color', styles)
                self.assertNotIn('scrollbar-width', styles)

    def test_scrollbar_is_the_opt_in_region_with_the_container_ring(self):
        region = declarations(self.rule(['.scrollbar']))
        self.assertEqual(region['color-scheme'], 'dark')
        self.assertNotIn('scrollbar-color', region)
        self.assertNotIn('scrollbar-width', region)
        self.assertEqual((region['overflow'], region['max-height'], region['max-width'], region['border-radius']),
                         ('auto', '11rem', '100%', '0px'))
        ring = declarations(self.rule(['.scrollbar:focus-visible']))
        self.assertEqual((ring['outline'], ring['outline-offset']), ('2px solid #ffa2a7', '-3px'))

    def test_the_native_fallback_has_a_solid_thin_thumb(self):
        webkit = {r.selectors: declarations(r) for r in self.rules if r.media == SUPPORTS_BRANCH and declarations(r)}
        self.assertEqual(webkit, {
            ('::-webkit-scrollbar',): {'width': '4px', 'height': '4px', 'background': 'transparent'},
            ('::-webkit-scrollbar-track', '::-webkit-scrollbar-corner'): {'background': 'transparent'},
            ('::-webkit-scrollbar-thumb',): {'background-color': THUMB},
            ('::-webkit-scrollbar-thumb:active',): {'background-color': HOVER},
        })
        firefox = {r.selectors: declarations(r) for r in self.rules if r.media == SUPPORTS_FALLBACK}
        self.assertEqual(firefox, {
            ('*',): {'scrollbar-width': 'thin', 'scrollbar-color': f'{THUMB} transparent'},
        })
        touch = self.rule(['*'], '(hover: none)')
        self.assertEqual(declarations(touch), {'scrollbar-width': 'auto', 'scrollbar-color': 'auto'})
        # Standard scrollbar-color / scrollbar-width never appear at top level (would disable ::-webkit-scrollbar in Chromium).
        top_standard = [r for r in self.rules if r.media is None and any(p in ('scrollbar-color', 'scrollbar-width') for p, _ in r.declarations)]
        self.assertEqual(top_standard, [])

    def test_forced_colours_reset_scrollbar_color_to_auto(self):
        forced = self.rule(['*'], '(forced-colors: active)')
        self.assertEqual(forced.declarations, [('scrollbar-color', 'auto')])
        self.assertLess(self.rules.index(self.rule(['html', '*'])), self.rules.index(forced))

    def test_the_carried_sheet_matches_the_overlay_scrollbar_contract(self):
        text = (STATIC / 'om-ui.css').read_text()
        for name, colour in (('track', TRACK), ('thumb', THUMB), ('thumb-hover', HOVER)):
            self.assertEqual(re.findall(r'--sb-' + name + r'\s*:\s*([^;]+);', text), [colour])
        self.assertIn(f'{OVERLAY_WEBKIT} {{ display: none; width: 0; height: 0; }}', text)
        self.assertIn(f'{OVERLAY_VIEW}, :where(html{OVERLAY_VIEW} :not(input, select)) {{ scrollbar-width: none; }}', text)
        self.assertIn(f'{OVERLAY_VIEW}:focus-visible {{ outline: 2px solid var(--bright); outline-offset: -3px; }}', text)
        self.assertEqual(text.count(f'{OVERLAY_WEBKIT} {{ display: initial; width: auto; height: auto; }}'), 2)
        self.assertEqual(text.count('.j3-sa-rails { display: none; }'), 2)
        self.assertIn(':is(.j3-sa-thumb, .j3-sa-arrow) { transition: none; }', text)

    def test_no_scrollbar_is_hidden_or_restyled_outside_the_owner_rules(self):
        hidden = re.compile(r'scrollbar-width\s*:\s*none|::-webkit-scrollbar\s*\{[^}]*display\s*:\s*none')
        for path in sorted(STATIC.glob('*.css')) + sorted(STATIC.glob('*.js')):
            text = path.read_text()
            if path.name == 'theme.css':
                self.assertIsNone(hidden.search(text), path.name)
                continue
            with self.subTest(path.name):
                if path.name == 'om-ui.css':
                    start = text.index('@supports selector(::-webkit-scrollbar)')
                    end = text.index('/* identity scopes', start)
                    overlay = text[start:end]
                    self.assertEqual(len(hidden.findall(overlay)), 2)
                    text = text[:start] + text[end:]
                    text = re.sub(r'--sb-(?:track|thumb|thumb-hover): #[0-9a-f]{6};', '', text)
                    self.assertNotIn('--sb-', text)
                self.assertIsNone(hidden.search(text))
                if path.name in ('om-ui.css', 'om-ui.js', 'common.js'):
                    text = re.sub(r'//[^\n]*|/\*.*?\*/', '', text, flags=re.S)
                self.assertNotRegex(text, r'scrollbar|scroll-?bar', 'scrollbar rules belong to theme.css or the kit')

    def test_every_scrollbar_rule_names_only_the_approved_roles_and_provider_marks_keep_their_colours(self):
        for rule in self.rules:
            for prop, value in rule.declarations:
                if 'scrollbar' in prop or '::-webkit-scrollbar' in ' '.join(rule.selectors):
                    for name in re.findall(r'--color-[a-z0-9-]+', value):
                        self.assertIn(name, ('--color-interaction-scrollbar-track', '--color-interaction-scrollbar-thumb',
                                             '--color-interaction-scrollbar-thumb-hover', '--color-interaction-selection-bg',
                                             '--color-surface-canvas', '--color-text-default', '--color-border-default'), prop)
        om_ui = (STATIC / 'om-ui.css').read_text()
        for colour in PROVIDER_MARKS:
            self.assertIn(colour, om_ui.lower(), 'a provider mark lost its identity colour (D22)')

    def test_copy_buttons_do_not_set_visible_copied_label_text(self):
        for name in ('om-dashboard.js', 'om-page-steps.js'):
            text = (STATIC / name).read_text()
            with self.subTest(name):
                self.assertNotRegex(text, r"(?:labelEl|copyLabel|lastChild)\.textContent\s*=\s*[^;\n]*'Copied'")


# ---------------------------------------------------------------- Chromium

DRIVER = r"""
const fs = require('node:fs');
const path = require('node:path');
const {chromium} = require(path.join(process.env.MODULES, 'playwright-core'));
const STATIC = process.env.STATIC;
const PAGES = process.env.PAGES;
const rows = n => Array.from({length: n}, (_, i) => `<p>row ${i}</p>`).join('');
const PAGE = `<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="stylesheet" href="/theme.css"><link rel="stylesheet" href="/ui.css">
<link rel="stylesheet" href="/probe.css"></head>
<body><main><h1>Scrollers</h1>
<div class="scrollbar" id="region" tabindex="0" role="region" aria-label="Log">${rows(40)}</div>
<div class="probe-nested" id="nested" tabindex="0" role="region" aria-label="Nested">${rows(40)}</div>
<pre id="pre">${'line\n'.repeat(80)}</pre>
<div class="table-scroll probe-table" id="tscroll" tabindex="0" role="region" aria-label="Table"><table class="table"><tbody><tr>${
  '<td>wide cell with a long unbroken value</td>'.repeat(14)}</tr></tbody></table></div>
<div class="probe-raw" id="raw">${'raw line\n'.repeat(80)}</div>
<textarea class="textarea" id="ta" aria-label="Notes">${'x\n'.repeat(60)}</textarea>
<div class="wb-vers probe-vers j3-scroll-x" id="vers">${'<span class="ver">v5.0.1</span>'.repeat(80)}</div>
${rows(80)}</main></body></html>`;
const PROBE = '.probe-nested{height:120px;overflow:auto}.probe-table{width:300px}.probe-vers{width:300px;overflow-x:auto;white-space:nowrap}.probe-raw{padding:6px 8px;max-height:12rem;overflow:auto;white-space:pre-wrap}';
const IDS = ['html', 'body', 'region', 'nested', 'pre', 'tscroll', 'raw', 'ta', 'vers'];

// Simulate an engine without ::-webkit-scrollbar (Firefox): swap the two @supports branches so the standard-property
// fallback branch applies in the same Chromium.
const fallbackSheet = text => text
  .replaceAll('@supports selector(::-webkit-scrollbar)', '@supports not (display: block)')
  .replaceAll('@supports not selector(::-webkit-scrollbar)', '@supports (display: block)');

async function open(browser, viewport, {mobile = false, fallback = false, forced = false, overlay = false, reducedMotion = false} = {}) {
  const context = await browser.newContext({viewport, isMobile: mobile, hasTouch: mobile, colorScheme: 'dark',
    forcedColors: forced ? 'active' : 'none', reducedMotion: reducedMotion ? 'reduce' : 'no-preference', deviceScaleFactor: 1});
  const page = await context.newPage();
  await page.route('**/*', route => {
    const name = new URL(route.request().url()).pathname;
    if (name === '/') {
      const body = overlay
        ? PAGE.replace('<link rel="stylesheet" href="/theme.css"><link rel="stylesheet" href="/ui.css">', '<link rel="stylesheet" href="/om-ui.css">')
          .replace('class="probe-nested"', 'class="probe-nested t-scroll"')
          .replace('</body>', '<script src="/om-ui.js"></script><script>CEUI.scrollMount()</script></body>')
        : PAGE;
      return route.fulfill({contentType: 'text/html', body});
    }
    if (name === '/probe.css') return route.fulfill({contentType: 'text/css', body: PROBE + (overlay ? '#nested{height:200px}.scrollbar{height:100px;overflow:auto}.probe-table{overflow:auto}' : '')});
    if (fallback && (name === '/theme.css' || name === '/om-ui.css')) {
      return route.fulfill({contentType: 'text/css', body: fallbackSheet(fs.readFileSync(path.join(STATIC, name.slice(1)), 'utf8'))});
    }
    return route.fulfill({path: path.join(STATIC, name.slice(1))});
  });
  await page.goto('https://scrollbar.invalid/');
  return {context, page};
}

const computed = page => page.evaluate(ids => {
  const out = {};
  for (const id of ids) {
    const el = id === 'html' ? document.documentElement : id === 'body' ? document.body : document.getElementById(id);
    const c = getComputedStyle(el);
    out[id] = {
      color: c.scrollbarColor, width: c.scrollbarWidth, scheme: c.colorScheme,
      gutter: Math.round(el.offsetWidth - el.clientWidth - parseFloat(c.borderLeftWidth) - parseFloat(c.borderRightWidth)),
      gutterH: Math.round(el.offsetHeight - el.clientHeight - parseFloat(c.borderTopWidth) - parseFloat(c.borderBottomWidth)),
      scrolls: el.scrollHeight > el.clientHeight || el.scrollWidth > el.clientWidth,
    };
  }
  return out;
}, IDS);

async function auditOverlay(browser, viewport) {
  const {context, page} = await open(browser, viewport, {overlay: true});
  const vertical = page.locator('#nested + .j3-sa-rails .is-v');
  const horizontal = page.locator('#vers + .j3-sa-rails .is-h');
  const pageRail = page.locator('.j3-sa-rails.is-page .is-v');
  const topArrow = vertical.locator('.j3-sa-arrow').first();
  const arrowOpacity = () => topArrow.evaluate(el => getComputedStyle(el).opacity);
  const styles = rail => rail.locator('.j3-sa-thumb').evaluate(el => {
    const c = getComputedStyle(el);
    return {opacity: c.opacity, width: c.width, height: c.height, color: c.backgroundColor,
      radius: c.borderRadius, transition: c.transitionDuration};
  });
  const settleThumb = (rail, expected) => page.waitForFunction(
    ({selector, expected}) => {
      const style = getComputedStyle(document.querySelector(selector));
      return Object.entries(expected).every(([property, value]) => style[property] === value);
    },
    {selector: rail === vertical ? '#nested + .j3-sa-rails .is-v .j3-sa-thumb' : '#vers + .j3-sa-rails .is-h .j3-sa-thumb', expected});
  const revealByScroll = (railSelector, target, axis, expected) => page.evaluate(({railSelector, target, axis, expected}) => new Promise((resolve, reject) => {
    const rail = document.querySelector(railSelector);
    const thumb = rail.querySelector('.j3-sa-thumb');
    const step = () => {
      if (target === 'window') {
        window.scrollTo(0, window.scrollY === 40 ? 41 : 40);
      } else {
        const el = document.getElementById(target);
        el[axis] = el[axis] === 40 ? 41 : 40;
      }
    };
    const read = () => {
      const c = getComputedStyle(thumb);
      return {opacity: c.opacity, width: c.width, height: c.height, color: c.backgroundColor,
        radius: c.borderRadius, transition: c.transitionDuration};
    };
    const deadline = performance.now() + 30000;
    let lastStep = performance.now();
    let done = false;
    let rafId = 0;
    let last = read();
    const fail = () => {
      if (done) return;
      done = true;
      cancelAnimationFrame(rafId);
      clearTimeout(timer);
      reject(new Error(`revealByScroll(${railSelector}) timed out after 30000ms: expected=${JSON.stringify(expected)} last=${JSON.stringify(last)}`));
    };
    const timer = setTimeout(fail, 30000);
    const check = () => {
      if (done) return;
      last = read();
      const now = performance.now();
      if (now >= deadline) {
        fail();
        return;
      }
      if (Object.entries(expected).every(([property, value]) => last[property] === value)) {
        done = true;
        cancelAnimationFrame(rafId);
        clearTimeout(timer);
        resolve(last);
        return;
      }
      if (!rail.classList.contains('is-shown') && now - lastStep >= 100) {
        lastStep = now;
        step();
      }
      rafId = requestAnimationFrame(check);
    };
    step();
    rafId = requestAnimationFrame(check);
  }), {railSelector, target, axis, expected});
  const rest = await styles(vertical);
  const rootRest = await styles(pageRail);
  const arrowRest = await arrowOpacity();
  const rootShown = await revealByScroll('.j3-sa-rails.is-page .is-v', 'window', 'scrollY', {opacity: '1'});
  await page.evaluate(() => window.scrollTo(0, 0));
  const gutters = await computed(page);
  const scroller = page.locator('#nested');
  const box = await scroller.boundingBox();
  const shown = await revealByScroll('#nested + .j3-sa-rails .is-v', 'nested', 'scrollTop', {opacity: '1', width: '4px'});
  await settleThumb(vertical, {opacity: '0'});

  await page.mouse.move(box.x + 20, box.y + 20);
  await settleThumb(vertical, {opacity: '1', width: '4px'});
  const inside = await styles(vertical);
  await page.mouse.move(box.x + box.width - 6, box.y + 20);
  await settleThumb(vertical, {width: '8px', backgroundColor: 'rgb(158, 35, 31)'});
  await page.waitForFunction(() => getComputedStyle(document.querySelector('#nested + .j3-sa-rails .is-v .j3-sa-arrow')).opacity === '1');
  const edge = await styles(vertical);
  const arrowExpanded = await arrowOpacity();
  const beforeArrow = await scroller.evaluate(el => el.scrollTop);
  await topArrow.click();
  const afterArrow = await scroller.evaluate(el => el.scrollTop);
  await page.mouse.move(box.x + 20, box.y + 20);
  await settleThumb(vertical, {opacity: '1', width: '4px'});
  const collapse = await styles(vertical);
  await page.mouse.move(box.x + box.width - 6, box.y + 20);
  const thumb = vertical.locator('.j3-sa-thumb');
  await thumb.hover();
  await settleThumb(vertical, {width: '8px'});
  const hover = await styles(vertical);
  const thumbBox = await thumb.boundingBox();
  await page.mouse.down();
  await page.mouse.move(thumbBox.x + thumbBox.width / 2, thumbBox.y + thumbBox.height / 2 + 40, {steps: 4});
  const dragging = await vertical.evaluate(el => el.classList.contains('is-drag'));
  const dragScroll = await scroller.evaluate(el => el.scrollTop);
  await page.mouse.up();
  const afterDrag = await scroller.boundingBox();
  await page.mouse.move(5, afterDrag.y >= 20 ? 5 : afterDrag.y + afterDrag.height + 20);
  await settleThumb(vertical, {opacity: '0'});
  const idle = await styles(vertical);

  // Scroll movement reveals the horizontal thumb without any pointer near the edge.
  const horizontalShown = await revealByScroll('#vers + .j3-sa-rails .is-h', 'vers', 'scrollLeft', {opacity: '1', height: '4px'});
  await context.close();

  const fallbacks = {};
  for (const [name, options] of Object.entries({touch: {mobile: true}, forced: {forced: true}, reduce: {reducedMotion: true}})) {
    const probe = await open(browser, viewport, {overlay: true, ...options});
    fallbacks[name] = await probe.page.locator('#nested').evaluate(el => {
      const native = getComputedStyle(el, '::-webkit-scrollbar');
      const rails = getComputedStyle(el.nextElementSibling);
      const thumb = getComputedStyle(el.nextElementSibling.querySelector('.j3-sa-thumb'));
      return {native: native.display, rails: rails.display, transition: thumb.transitionDuration};
    });
    await probe.context.close();
  }
  return {rest, shown, inside, edge, hover, idle, collapse, horizontalShown, dragging, dragScroll,
    arrowRest, arrowExpanded, arrowStep: beforeArrow - afterArrow, rootRest, rootShown,
    gutters: [gutters.nested.gutter, gutters.vers.gutterH], fallbacks};
}

// Audit every scroll area on rendered Files and Passwords pages.
// verifies om-ui.css is loaded (never retired theme.css/ui.css), standard scrollbar properties
// stay auto on Chromium, and kit overlay scroll areas (.t-scroll, [data-j3-scroll="overlay"]) hide the native gutter (0 px).
async function auditRealPage(browser, pageFile) {
  const context = await browser.newContext({viewport: {width: 1440, height: 900}, colorScheme: 'dark', deviceScaleFactor: 1});
  const page = await context.newPage();
  const html = fs.readFileSync(path.join(PAGES, pageFile), 'utf8');
  await page.route('**/*', route => {
    const u = new URL(route.request().url());
    if (u.pathname === '/') return route.fulfill({contentType: 'text/html', body: html});
    const m = u.pathname.match(/\/app\/(.+)$/);
    const rel = m ? m[1] : u.pathname.slice(1);
    const fp = path.join(STATIC, rel);
    if (fs.existsSync(fp) && fs.statSync(fp).isFile()) return route.fulfill({path: fp});
    return route.fulfill({status: 204, body: ''});
  });
  await page.goto('https://scrollbar.invalid/', {waitUntil: 'domcontentloaded'});
  const result = await page.evaluate(() => {
    const sheetNames = [...document.querySelectorAll('link[rel="stylesheet"]')].map(l => l.href.split('/').pop());
    const hasKit = sheetNames.includes('om-ui.css');
    const legacy = sheetNames.filter(n => ['theme.css', 'ui.css'].includes(n));
    // Ensure real kit scrollable containers are present on the page even without live backend data.
    const host = document.createElement('div');
    host.id = 'audit-scrollers';
    host.innerHTML = [
      '<div class="t-scroll" style="height:120px;overflow:auto">' + '<p>line</p>'.repeat(40) + '</div>',
      '<div data-j3-scroll="overlay" style="height:120px;overflow:auto">' + '<p>row</p>'.repeat(40) + '</div>',
      '<div class="t-scroll" style="width:200px;overflow-x:auto;white-space:nowrap">' + '<span>item </span>'.repeat(60) + '</div>',
      '<pre style="height:120px;overflow:auto">' + 'raw\n'.repeat(40) + '</pre>',
    ].join('');
    document.body.append(host);
    window.CEUI.scrollMount(host, true);
    const scrollers = [];
    const bad = [];
    if (!hasKit) bad.push({reason: 'missing om-ui.css', sheetNames});
    if (legacy.length) bad.push({reason: 'legacy sheets present', legacy});
    for (const el of [document.documentElement, ...document.querySelectorAll('*')]) {
      const c = getComputedStyle(el);
      const ovY = c.overflowY, ovX = c.overflowX;
      const canScrollY = (ovY === 'auto' || ovY === 'scroll') && el.scrollHeight > el.clientHeight;
      const canScrollX = (ovX === 'auto' || ovX === 'scroll') && el.scrollWidth > el.clientWidth;
      if (!canScrollY && !canScrollX) continue;
      const gutterV = Math.round(el.offsetWidth - el.clientWidth - parseFloat(c.borderLeftWidth) - parseFloat(c.borderRightWidth));
      const gutterH = Math.round(el.offsetHeight - el.clientHeight - parseFloat(c.borderTopWidth) - parseFloat(c.borderBottomWidth));
      const isOverlay = el.classList.contains('t-scroll') || el.getAttribute('data-j3-scroll') === 'overlay';
      const okStd = c.scrollbarColor === 'auto' && c.scrollbarWidth === 'auto';
      const okOverlay = isOverlay && (!canScrollY || gutterV === 0) && (!canScrollX || gutterH === 0);
      scrollers.push({tag: el.tagName, cls: el.className, isOverlay, gutterV, gutterH, color: c.scrollbarColor, width: c.scrollbarWidth});
      if (!okStd || !okOverlay) bad.push({tag: el.tagName, cls: el.className, isOverlay, gutterV, gutterH, color: c.scrollbarColor, width: c.scrollbarWidth});
    }
    return {count: scrollers.length, nonThemed: bad.length, bad};
  });
  await context.close();
  return result;
}

// Verify SPEC-5.0 copy feedback (green ✓, no visible "Copied" text, tooltip "Copied", polite status, red ✕ + select on failure)
// via om-work-read.js and j3ScrollReveal (sets data-j3-scrolling on scroll and clears after 800ms) via common.js.
async function testCopyAndScrollReveal(browser) {
  const context = await browser.newContext({viewport: {width: 1280, height: 800}, colorScheme: 'dark', deviceScaleFactor: 1});
  const page = await context.newPage();
  const body = `<!doctype html><html lang="en"><head><meta charset="utf-8">
    <meta name="om-deployment" content='{"timeZone":"Asia/Shanghai"}'>
    <link rel="stylesheet" href="/om-ui.css"></head>
    <body>
      <div id="sc" style="height:100px;overflow:auto">${'<p>line</p>'.repeat(40)}</div>
      <div data-part="cmd">
        <code id="src">omctl status</code>
        <button id="copyBtn" type="button" class="btn sm" aria-label="Copy command">
          <svg class="ic ic-xs" viewBox="0 0 16 16" aria-hidden="true"><use href="#ic-copy"/></svg>
          <span data-copy-lbl>Copy command</span>
        </button>
      </div>
      <span id="status" class="vh" role="status" aria-live="polite" aria-atomic="true"></span>
    </body></html>`;
  await page.route('**/*', route => {
    const name = new URL(route.request().url()).pathname;
    if (name === '/') return route.fulfill({contentType: 'text/html', body});
    return route.fulfill({path: path.join(STATIC, name.slice(1))});
  });
  await page.goto('https://scrollbar.invalid/');
  const out = await page.evaluate(async () => {
    const {showCopyFeedback} = await import('/om-work-read.js');
    await import('/common.js');
    const btn = document.getElementById('copyBtn');
    const lbl = btn.querySelector('[data-copy-lbl]');
    const status = document.getElementById('status');
    const src = document.getElementById('src');
    const beforeW = Math.round(btn.getBoundingClientRect().width);
    showCopyFeedback(btn, true, {statusEl: status, sourceEl: src});
    const okIcon = btn.querySelector('svg.ic');
    const okState = {
      label: lbl.textContent,
      widthDelta: Math.abs(Math.round(btn.getBoundingClientRect().width) - beforeW),
      title: btn.getAttribute('title'),
      copiedAttr: btn.hasAttribute('data-copied'),
      iconColor: getComputedStyle(okIcon).color,
      hasCheckClass: okIcon.classList.contains('t-ok'),
      status: status.textContent,
    };
    showCopyFeedback(btn, false, {statusEl: status, sourceEl: src});
    const failIcon = btn.querySelector('svg.ic');
    const failState = {
      label: lbl.textContent,
      copiedAttr: btn.hasAttribute('data-copied'),
      failedAttr: btn.hasAttribute('data-copy-failed'),
      iconColor: getComputedStyle(failIcon).color,
      hasDangerClass: failIcon.classList.contains('t-danger'),
      selected: window.getSelection().toString(),
      status: status.textContent,
    };
    const sc = document.getElementById('sc');
    sc.scrollTop = 40;
    sc.dispatchEvent(new Event('scroll'));
    const scrollingOn = sc.hasAttribute('data-j3-scrolling');
    await new Promise(r => setTimeout(r, 950));
    const scrollingAfter = sc.hasAttribute('data-j3-scrolling');
    return {okState, failState, scrollingOn, scrollingAfter};
  });
  await context.close();
  return out;
}

(async () => {
  const browser = await chromium.launch({executablePath: process.env.CHROMIUM, headless: true,
    ignoreDefaultArgs: ['--hide-scrollbars']});
  const report = {};
  try {
    for (const [name, viewport, mobile] of [['1440', {width: 1440, height: 900}, false], ['412', {width: 412, height: 915}, false],
                                            ['412-touch', {width: 412, height: 915}, true]]) {
      const {context, page} = await open(browser, viewport, {mobile});
      const r = report[name] = {computed: await computed(page)};
      r.overflow = await page.evaluate(() => ({scroll: document.documentElement.scrollWidth, client: document.documentElement.clientWidth,
        fits: [...document.querySelectorAll('main > *')].every(e => e.getBoundingClientRect().right <= document.documentElement.clientWidth + 1)}));
      if (!mobile) {
        await page.evaluate(() => document.body.focus());
        for (let i = 0; i < 12 && await page.evaluate(() => document.activeElement.id !== 'region'); i++) await page.keyboard.press('Tab');
        r.keyboard = await page.evaluate(() => { const e = document.activeElement, c = getComputedStyle(e);
          return {id: e.id, label: e.getAttribute('aria-label'), role: e.getAttribute('role'), ring: [c.outlineWidth, c.outlineStyle, c.outlineColor, c.outlineOffset]}; });
        const settled = async () => { let last = -1, now = await page.evaluate(() => document.getElementById('region').scrollTop);
          while (now !== last) { last = now; await page.waitForTimeout(250); now = await page.evaluate(() => document.getElementById('region').scrollTop); }
          return now; };
        await page.keyboard.press('PageDown'); const down = await settled();
        await page.keyboard.press('End'); const end = await settled();
        await page.keyboard.press('Home'); const home = await settled();
        r.keyboard.scroll = {down, end, home};
      }
      await context.close();
      const forced = await open(browser, viewport, {mobile, forced: true});
      report[name].forced = await computed(forced.page);
      await forced.context.close();
    }

    const fb = await open(browser, {width: 1440, height: 900}, {fallback: true});
    report.fallback = (await computed(fb.page)).nested;
    await fb.context.close();

    report.overlay = {};
    for (const width of [411, 1440]) report.overlay[width] = await auditOverlay(browser, {width, height: 900});

    report.kitFallback = {};
    for (const [mode, options] of Object.entries({touch: {mobile: true}, forced: {forced: true}})) {
      const probe = await open(browser, {width: 411, height: 900}, {overlay: true, fallback: true, ...options});
      report.kitFallback[mode] = await probe.page.evaluate(() => {
        const region = document.querySelector('#nested');
        const other = document.querySelector('#raw');
        return {
          mounted: region.dataset.j3Scroll,
          otherMounted: other.hasAttribute('data-j3-scroll'),
          rails: getComputedStyle(region.nextElementSibling).display,
          widths: [region, other].map(el => getComputedStyle(el).scrollbarWidth),
        };
      });
      await probe.context.close();
    }

    report.realPages = {
      'files.html': await auditRealPage(browser, 'files.html'),
      'passwords.html': await auditRealPage(browser, 'passwords.html'),
    };
    report.copyAndReveal = await testCopyAndScrollReveal(browser);
  } finally { await browser.close(); }
  console.log(JSON.stringify(report));
})().catch(error => { console.error(error); process.exitCode = 1; });
"""


def chromium_reason():
    if not (CHROMIUM.exists() and node_major() >= 24):
        return None, 'needs Chromium (%s) and node 24 or newer' % CHROMIUM
    return engine_modules()


@unittest.skipUnless(CHROMIUM.exists(), 'needs the system Chromium')
class ScrollbarChromiumTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        modules, reason = chromium_reason()
        if modules is None:
            raise unittest.SkipTest(reason)
        assets = Assets(ROOT / 'kit/browser/ui')
        with tempfile.TemporaryDirectory(prefix='om-scrollbar-pages-') as folder:
            rendered = pathlib.Path(folder)
            for out_name, tpl, route in (
                ('files.html', 'renovation/files.html', '/files'),
                ('passwords.html', 'renovation/passwords.html', '/passwords'),
            ):
                (rendered / out_name).write_bytes(
                    assets.page(tpl, 'CSRF-TOKEN', 'owner@example.test', instance=instances.MAIN, path=route))
            result = subprocess.run([NODE, '-'], input=DRIVER, text=True, capture_output=True, timeout=240,
                                    env={'PATH': '/usr/bin:/bin', 'MODULES': str(modules), 'STATIC': str(STATIC),
                                         'PAGES': str(rendered), 'CHROMIUM': str(CHROMIUM)})
        if result.returncode:
            raise AssertionError(result.stdout + result.stderr)
        cls.report = json.loads(result.stdout.strip().splitlines()[-1])

    def test_the_contract_is_computed_on_the_page_and_on_every_nested_scroller(self):
        for name in ('1440', '412', '412-touch'):
            for id_, c in self.report[name]['computed'].items():
                with self.subTest(viewport=name, element=id_):
                    self.assertEqual((c['color'], c['width'], c['scheme']), ('auto', 'auto', 'dark'))
        scrolling = {k for k, c in self.report['1440']['computed'].items() if c['scrolls']}
        self.assertTrue({'region', 'nested', 'pre', 'tscroll', 'raw', 'ta', 'vers'} <= scrolling, scrolling)
        for id_ in ('region', 'nested', 'pre', 'raw', 'ta'):
            self.assertEqual(self.report['1440']['computed'][id_]['gutter'], 4, id_)
        self.assertEqual(self.report['1440']['computed']['vers']['gutterH'], 4)

    def test_the_page_does_not_overflow_sideways_at_1440_and_412(self):
        for name in ('1440', '412', '412-touch'):
            with self.subTest(name):
                over = self.report[name]['overflow']
                self.assertLessEqual(over['scroll'], over['client'])
                self.assertTrue(over['fits'])

    def test_a_named_region_keeps_its_name_ring_and_keyboard_scrolling(self):
        for name in ('1440', '412'):
            with self.subTest(name):
                k = self.report[name]['keyboard']
                self.assertEqual((k['id'], k['label'], k['role']), ('region', 'Log', 'region'))
                self.assertEqual(k['ring'], ['2px', 'solid', 'rgb(255, 162, 167)', '-3px'])
                self.assertGreater(k['scroll']['down'], 0)
                self.assertGreater(k['scroll']['end'], k['scroll']['down'])
                self.assertEqual(k['scroll']['home'], 0)

    def test_the_native_fallback_has_the_thumb_colour_when_webkit_rules_are_unavailable(self):
        fb = self.report['fallback']
        self.assertEqual((fb['width'], fb['color']), ('thin', 'rgb(200, 26, 26) rgba(0, 0, 0, 0)'))

    def test_forced_colours_keep_scrollbar_color_auto(self):
        for name in ('1440', '412', '412-touch'):
            for id_, c in self.report[name]['forced'].items():
                with self.subTest(viewport=name, element=id_):
                    self.assertEqual(c['color'], 'auto')

    def test_the_kit_overlay_expands_over_the_gutter_and_hides_when_idle(self):
        for width, overlay in self.report['overlay'].items():
            with self.subTest(width=width):
                self.assertEqual(overlay['gutters'], [0, 0])
                self.assertEqual(overlay['rest']['opacity'], '0')
                self.assertEqual(overlay['rest']['radius'], '999px')
                for state in ('shown', 'inside', 'collapse'):
                    self.assertEqual((overlay[state]['opacity'], overlay[state]['width'], overlay[state]['color']),
                                     ('1', '4px', 'rgb(200, 26, 26)'))
                for state in ('edge', 'hover'):
                    self.assertEqual((overlay[state]['width'], overlay[state]['color']), ('8px', 'rgb(158, 35, 31)'))
                self.assertEqual(overlay['shown']['height'], overlay['edge']['height'])
                self.assertEqual((overlay['arrowRest'], overlay['arrowExpanded'], overlay['arrowStep']), ('0', '1', 26))
                self.assertTrue(overlay['dragging'])
                self.assertGreater(overlay['dragScroll'], 40)
                self.assertEqual(overlay['idle']['opacity'], '0')
                self.assertEqual((overlay['horizontalShown']['opacity'], overlay['horizontalShown']['height']), ('1', '4px'))
                self.assertEqual((overlay['rootRest']['opacity'], overlay['rootShown']['opacity']), ('0', '1'))
                self.assertIn('0.1s', overlay['edge']['transition'].split(', '))
                self.assertIn('0.25s', overlay['collapse']['transition'].split(', '))
                self.assertTrue(overlay['idle']['transition'].startswith('0.3s'))

    def test_the_kit_overlay_respects_touch_forced_colours_and_reduced_motion(self):
        for width, overlay in self.report['overlay'].items():
            fallbacks = overlay['fallbacks']
            for mode in ('touch', 'forced'):
                with self.subTest(width=width, mode=mode):
                    self.assertEqual(fallbacks[mode]['rails'], 'none')
                    self.assertNotEqual(fallbacks[mode]['native'], 'none')
            self.assertEqual(fallbacks['reduce']['transition'], '0s')

    def test_non_webkit_touch_and_forced_colours_restore_nested_system_bars(self):
        for mode in ('touch', 'forced'):
            with self.subTest(mode=mode):
                actual = self.report['kitFallback'][mode]
                self.assertEqual(actual, {'mounted': 'overlay', 'otherMounted': False,
                                          'rails': 'none', 'widths': ['auto', 'auto']})

    def test_real_pages_have_zero_non_themed_scroll_areas(self):
        for name in ('files.html', 'passwords.html'):
            with self.subTest(page=name):
                audit = self.report['realPages'][name]
                self.assertGreater(audit['count'], 0)
                self.assertEqual(audit['nonThemed'], 0, audit['bad'])

    def test_copy_button_shows_green_check_not_copied_text_and_scroll_reveal_toggles(self):
        res = self.report['copyAndReveal']
        ok = res['okState']
        self.assertEqual(ok['label'], 'Copy command')
        self.assertEqual(ok['widthDelta'], 0)
        self.assertEqual(ok['title'], 'Copied')
        self.assertTrue(ok['copiedAttr'])
        self.assertTrue(ok['hasCheckClass'])
        self.assertEqual(ok['iconColor'], 'rgb(130, 217, 160)')
        self.assertEqual(ok['status'], 'Copied')
        fail = res['failState']
        self.assertEqual(fail['label'], 'Copy command')
        self.assertFalse(fail['copiedAttr'])
        self.assertTrue(fail['failedAttr'])
        self.assertTrue(fail['hasDangerClass'])
        self.assertEqual(fail['iconColor'], 'rgb(240, 113, 120)')
        self.assertEqual(fail['selected'], 'omctl status')
        self.assertEqual(fail['status'], 'Copy failed: select the text and copy it')
        self.assertTrue(res['scrollingOn'])
        self.assertFalse(res['scrollingAfter'])


if __name__ == '__main__':
    unittest.main()
