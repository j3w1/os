// Proof tooling for the new page template, top bar and date picker (renovation S0, #774).
//
//   node tests/ui/s0.mjs proof     everything below; exit 1 on any fault
//   node tests/ui/s0.mjs serve [--port N]      the local fixture server only, for looking at the page by hand
//
// What it proves, offline, against the page the real server assembles (kit/lib/om_browser_ui/server.py renders it; the fixture
// server below only answers its requests):
//   1  the fixture switch: the page and the Workboard read answer only when this server was started with
//      OM_UI_V3_FIXTURE_MODE=test|dev-preview AND the request names ?fixture=v3.2.1; request headers never enable it;
//   2  the template loads only the carried files, in order, and nothing else is requested;
//   3  the top bar measures 40 px at all four asserted screens. A 41 px bar fails.
//   4  the date picker kit cell (closed, open, range, invalid, disabled) at all nine screens: the carried align-check.mjs run
//      unchanged on the nine K.<width> frames, and the layout rules of the carried layout-check.mjs (V1-V4, D49) run from its own
//      source, plus the C7 date picker assertions;
//   5  the picker works on the real page at mouse and touch widths: open, choose, month arrows, typed text, range order, no native
//      date input, one open calendar at a time; by keyboard alone (roving day, across months, Enter); the help text stays described;
//   5b an empty picker, and clearing, show the China month of the page's clock (a clock outside Dec 2026, in the China zone);
//   3b the bar's three links are the site's real paths, and the live bar is 40 px high.
// The fixture is never reachable from the production server: it has no code that reads the fixture variable or query.
import assert from 'node:assert/strict';
import { compactFrameProbe, compactTouchLayout } from './compact-layout.mjs';
import { projectNow } from './board-fixture.mjs';
import { execFileSync, spawn } from 'node:child_process';
import { createServer } from 'node:http';
import { readFileSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  FIXTURE_CLOCK, FIXTURE_ENV_VAR, FIXTURE_VERSION, FIXTURES_DIR, REPO_ROOT, STATIC_DIR,
  attachPageDiagnostics, chromiumExecutable, createGuardedContext, fixtureGateStatus, frozenClockScript, isRegularFile,
  loadPlaywright, requireFixtureOptIn, waitForPageReady,
} from './harness.mjs';

const HERE = dirname(fileURLToPath(import.meta.url));
export const ROUTE = '/renovation/kit';
export const SCREENS = Object.freeze([[3440, 1440], [2560, 1440], [1920, 1080], [1440, 900], [1024, 768], [768, 1024], [750, 665], [411, 793], [390, 844]]);
export const ASSERTED = Object.freeze([[390, 844], [411, 793], [750, 665], [1440, 900]]);
const TOUCH = [390, 411, 750, 768];
const MIME = { '.css': 'text/css; charset=utf-8', '.js': 'text/javascript; charset=utf-8', '.svg': 'image/svg+xml', '.woff2': 'font/woff2' };
// D80: the bar is 40 px on both mouse and touch
export const NATURAL_BAR = { mouse: 40, touch: 40 };
export const BAR_LINKS = Object.freeze(['/', '/browser', '/phone']);
const heightFault = (live, want) => live !== want ? `the bar is ${live} px tall, D80 says ${want}` : null;
const TEMPLATE_ASSETS = ['om-font.css', 'om-ui.css', 'om-ui.js', 'om-site.js'];
const PAGE_ASSETS = [...TEMPLATE_ASSETS, 'common.js', 'om-work-pages.js', 'om-work-read.js', 'fonts/SourceCodeVF-Upright.ttf.woff2'];
const REGISTRY_PAGE = '/s0/registry';
const REGISTRY_MODULE = '/s0/registry.mjs';
const UNTRUSTED_TEXT = '<script>unexpected()</script><img src=x onerror="unexpected()"> &';

// ---- the page, exactly as the production server assembles it ----
export function renderRoute(route = ROUTE) {
  const code = `
import json, sys
sys.path.insert(0, ${JSON.stringify(join(REPO_ROOT, 'kit', 'lib'))})
from om_browser_ui import server, web
assets = server.Assets()
name = server.RENOVATION_ROUTES[${JSON.stringify(route)}]
csp = dict(web.security_headers({'origin': ''}))['Content-Security-Policy']
print(json.dumps({'html': assets.page(name, 'fixture-csrf', 'owner@example.com').decode('utf-8'), 'csp': csp}))
`;
  return JSON.parse(execFileSync('python3', ['-I', '-c', code], { encoding: 'utf8', maxBuffer: 1 << 24 }));
}

function fixtureRows() {
  const fx = JSON.parse(readFileSync(join(FIXTURES_DIR, 'fixtures.json'), 'utf8'));
  const rows = [];
  const walk = n => { if (!n.job && n.role !== 'director') rows.push({ node: n.id, role: n.role, status: n.st }); for (const k of n.kids || []) walk(k); };
  for (const part of Object.values(fx.agents['17'])) for (const n of Array.isArray(part) ? part : [part]) if (n) walk(n);
  rows.push({ node: 'director', role: 'director', status: 'working' }, { node: 'fixture-worker', role: 'worker', status: 'working' });
  return rows;
}

// the one non-production page: nine K.<width> frames, each the template's own content, mounted by the template's own adapter
function specimen(real) {
  const head = /<head>[\s\S]*?<\/head>/.exec(real.html)[0].replace('</head>', `<script>${frozenClockScript()}</script></head>`);
  const sprite = /<body>\s*(<svg[\s\S]*?<\/svg>)\s*<div class="vp"/.exec(real.html)[1];
  const content = /<div class="page">\n([\s\S]*?)\n<\/div>\n<\/div>\n<script src/.exec(real.html)[1];
  const uiJs = /<script src="([^"]+om-ui\.js)">/.exec(real.html)[1];
  const siteJs = /<script src="([^"]+om-site\.js)">/.exec(real.html)[1];
  const frames = SCREENS.map(([w]) => {
    const touch = TOUCH.includes(w);
    const body = content.replaceAll('kit-d-', `kit-${w}-d-`).replaceAll('kit-date-title', `kit-${w}-title`);
    return `<figure data-frame="K.${w}"><div class="vp${w === 411 ? ' w-411' : ''}" data-w="${w}"${touch ? ' data-touch' : ''} style="width:${w}px"><div class="page">${body}</div></div></figure>`;
  }).join('\n');
  return `<!doctype html>\n<html lang="en" data-expect-ready="1">${head}
<body>${sprite}<main id="app">${frames}</main>
<script src="${uiJs}"></script>
<script src="${siteJs}"></script>
<script>
(async () => {
  await Promise.all([document.fonts.ready, window.CESite.timeReady]);
  for (const vp of document.querySelectorAll('#app .vp')) {
    window.CESite.mount(vp);
    window.CESite.drawBar(vp.querySelector(':scope > .page'), { working: 8, at: new Date() });
    // These synthetic frames select their own pointer mode inside one mouse context.
    window.CEUI.hitCells(vp);
  }
  requestAnimationFrame(() => requestAnimationFrame(() => { document.documentElement.dataset.ready = '1'; }));
})();
</script></body></html>`;
}

// ---- the local fixture server ----
export async function startServer({ env = process.env, port = 0, inbox } = {}) {
  const real = renderRoute();
  const cells = specimen(real);
  const registry = real.html
    .replace('<div class="page">', '<div class="page"><div hidden data-om-mount="test-component"></div>')
    .replace('</body>', `<script type="module" src="${REGISTRY_MODULE}"></script></body>`);
  const rows = fixtureRows();
  const needsYou = {
    coverage: 'complete',
    cards: (inbox?.cards || []).map(card => ({ kind: 'decision', title: card.title, from: card.plan,
      opened_at: FIXTURE_CLOCK.epochMs / 1000 - 3600 })),
  };
  const nowBoard = projectNow(
    { work: [], releases: [], agents: rows, steps: [], build: [{ needs_you: needsYou }] },
    FIXTURE_CLOCK.epochMs / 1000,
  );
  // Keep the adapter's synthetic posts state as well as the production Now shape.
  const inboxBoard = inbox?.posts ? {
    ...nowBoard,
    build: nowBoard.build.map(row => ({ ...row, needs_you: { ...row.needs_you, posts: inbox.posts } })),
  } : nowBoard;
  const send = (res, status, type, body, extra = {}) => { res.writeHead(status, { 'Content-Type': type, 'Cache-Control': 'no-store', ...extra }); res.end(body); };
  const hits = [];
  const server = createServer((req, res) => {
    const url = new URL(req.url || '/', 'http://127.0.0.1');
    hits.push(url.pathname + url.search);
    const gate = () => { const g = requireFixtureOptIn(req.url || '/', env); if (!g.allowed) send(res, g.status, 'text/plain', g.error + '\n'); return g.allowed; };
    if (url.pathname === ROUTE) { if (gate()) send(res, 200, 'text/html; charset=utf-8', real.html, { 'Content-Security-Policy': real.csp }); return; }
    if (url.pathname === '/s0/cells') { if (gate()) send(res, 200, 'text/html; charset=utf-8', cells); return; }
    if (url.pathname === REGISTRY_PAGE) {
      if (gate()) send(res, 200, 'text/html; charset=utf-8', registry, { 'Content-Security-Policy': real.csp });
      return;
    }
    if (url.pathname === REGISTRY_MODULE && fixtureGateStatus(env).allowed) {
      send(res, 200, MIME['.js'], `
        window.CESite.mount('test-component', async element => {
          element.dataset.draws = String(Number(element.dataset.draws || '0') + 1);
          await new Promise(resolve => { window.finishRender = resolve; });
          const label = ${JSON.stringify(UNTRUSTED_TEXT)};
          const markup = window.CEUI.sg('ok') + window.CEUI.badge('neutral', label);
          element.replaceChildren(window.CESite.nodes(markup));
          window.CESite.setStatus(element, { subject: 'usage', status: '41% of week used', tone: 'warn' });
        });
      `);
      return;
    }
    if (url.pathname === '/api/om') {
      // the Workboard's own read, answered from the fixture, only on a server started in the trusted mode
      if (!fixtureGateStatus(env).allowed) return send(res, 403, 'application/json', '{"error":"fixture refused"}');
      if (url.searchParams.get('view') !== 'now') return send(res, 404, 'text/plain', 'Not found\n');
      return send(res, 200, 'application/json', JSON.stringify({ ok: true, board: inboxBoard }));
    }
    if (url.pathname === '/api/status') {
      if (!fixtureGateStatus(env).allowed || req.headers['x-om-csrf'] !== 'fixture-csrf') {
        return send(res, 403, 'application/json', '{"error":"fixture refused"}');
      }
      return send(res, 200, 'application/json', '{"ok":true,"stop_control":{"available":true,"stopped":false}}');
    }
    const m = /^\/static\/[0-9a-f]+\/app\/(.+)$/.exec(url.pathname);
    if (m && !m[1].includes('..')) {
      const target = resolve(STATIC_DIR, m[1]);
      if (target.startsWith(STATIC_DIR + '/') && isRegularFile(target)) {
        return send(res, 200, MIME[target.slice(target.lastIndexOf('.'))] || 'application/octet-stream', readFileSync(target));
      }
    }
    send(res, 404, 'text/plain', 'Not found\n');
  });
  await new Promise((ok, bad) => { server.once('error', bad); server.listen(port, '127.0.0.1', ok); });
  const baseUrl = `http://127.0.0.1:${server.address().port}`;
  return {
    baseUrl, hits, rows,
    close: () => new Promise(r => {
      server.closeAllConnections?.();
      server.close(() => r());
    }),
  };
}

// ---- browser helpers ----
async function open(browser, baseUrl, [w, h], path, clock = FIXTURE_CLOCK) {
  const touch = TOUCH.includes(w), violations = [];
  const ctx = await createGuardedContext(browser, baseUrl, {
    viewport: { width: w, height: h }, colorScheme: 'dark', reducedMotion: 'reduce', hasTouch: touch, isMobile: touch, deviceScaleFactor: 1,
  }, { onViolation: m => violations.push(m) });
  await ctx.addInitScript(frozenClockScript(clock));
  const page = await ctx.newPage();
  const diag = attachPageDiagnostics(page, { originViolations: violations });
  const requests = [];
  page.on('request', r => requests.push(r.url()));
  await page.goto(baseUrl + path, { waitUntil: 'load', timeout: 30000 });
  await waitForPageReady(page);
  return { ctx, page, diag, requests };
}

// The carried layout-check.mjs is one script bound to the harness kit page, so its rules are read from its own source and run
// here unchanged: the V1-V4 / D49 / Agent Map frame checks (they apply to any #app [data-frame] .vp).
export const layoutProbes = compactFrameProbe;

async function layoutFaults(page) {
  const frame = layoutProbes();
  const VPH = Object.fromEntries(SCREENS);
  const res = await page.evaluate(`(${frame})({ rootSel: '#app', compact: true, VPH: ${JSON.stringify(VPH)} })`);
  const compact = await compactTouchLayout(page);
  const faults = [...res.faults, ...compact.faults];
  if (!compact.n.controls) faults.push('K2 no touch controls were measured');
  // C7 · the date picker's own assertions in the carried checker
  const c7 = await page.evaluate(() => {
    const out = [], vis = el => !!el && el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden';
    for (const f of document.querySelectorAll('#app [data-frame]')) {
      const id = f.dataset.frame, ds = [...f.querySelectorAll('[data-t-date]')];
      if (ds.length < 5) out.push(`${id}: C7 date picker shows ${ds.length} states, 5 expected`);
      if (!ds.some(d => vis(d.querySelector('.t-date-cal')))) out.push(`${id}: C7 no open calendar`);
      if (!ds.some(d => d.classList.contains('is-invalid'))) out.push(`${id}: C7 no invalid state`);
      if (!ds.some(d => d.classList.contains('is-disabled'))) out.push(`${id}: C7 no disabled state`);
      if (!ds.some(d => d.querySelector('.t-date-input')?.value === 'All')) out.push(`${id}: C7 no "All" default`);
      if (f.querySelectorAll('[data-date-range] [data-t-date]').length !== 2) out.push(`${id}: no range pair`);
      for (const c of f.querySelectorAll('[data-t-date-clear]')) if (!c.getAttribute('aria-label')) out.push(`${id}: C7 clear button has no name`);
      for (const c of f.querySelectorAll('.t-date-input')) if (/\d{4}-\d{2}-\d{2}/.test(c.value)) out.push(`${id}: C7 date shown as ${c.value}, not a short China date`);
      if (f.querySelector('input[type="date"], .t-date-native')) out.push(`${id}: a native date input is on the page`);
    }
    return out;
  });
  return { faults: [...faults, ...c7], n: res.n };
}

const state0 = (page, id) => page.evaluate(i => ({ value: document.getElementById(i).closest('.t-date').dataset.value, text: document.getElementById(i).value }), id);

// ---- the proof ----
export async function proof() {
  const faults = [], report = {};
  const { chromium } = loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  const trusted = { ...process.env, [FIXTURE_ENV_VAR]: 'test' };
  const srv = await startServer({ env: trusted });
  const { needsYou } = JSON.parse(readFileSync(join(FIXTURES_DIR, 'fixtures.json'), 'utf8'));
  const fixtureQuery = `?fixture=${FIXTURE_VERSION}`;
  const note = (label, list) => { for (const f of list) faults.push(`${label}: ${f}`); };
  try {
    // 1 · the fixture switch
    {
      const get = async (server, path, headers = {}) => (await fetch(server.baseUrl + path, { headers, redirect: 'manual' })).status;
      const off = await startServer({ env: { ...process.env, [FIXTURE_ENV_VAR]: '' } });
      const odd = await startServer({ env: { ...process.env, [FIXTURE_ENV_VAR]: 'production' } });
      const spoof = { 'X-Fixture': FIXTURE_VERSION, 'X-Forwarded-Host': 'localhost', Host: '127.0.0.1', 'X-OM-Fixture-Mode': 'test' };
      const got = {
        untrusted: await get(off, ROUTE + fixtureQuery), untrustedHeaders: await get(off, ROUTE, spoof), unknownMode: await get(odd, ROUTE + fixtureQuery),
        untrustedRead: await get(off, '/api/om?view=now'), noQuery: await get(srv, ROUTE), headersOnly: await get(srv, ROUTE, spoof),
        wrongVersion: await get(srv, ROUTE + '?fixture=v9'), trusted: await get(srv, ROUTE + fixtureQuery), read: await get(srv, '/api/om?view=now'),
      };
      await off.close(); await odd.close();
      const want = { untrusted: 403, untrustedHeaders: 403, unknownMode: 403, untrustedRead: 403, noQuery: 400, headersOnly: 400, wrongVersion: 400, trusted: 200, read: 200 };
      for (const [k, v] of Object.entries(want)) if (got[k] !== v) faults.push(`fixture switch: ${k} answered ${got[k]}, expected ${v}`);
      report.fixtureSwitch = got;
    }

    // The real template defers boot for its page module and waits for that module's asynchronous first render.
    {
      const withInbox = await startServer({ env: trusted, inbox: needsYou });
      const violations = [];
      const ctx = await createGuardedContext(browser, withInbox.baseUrl, {}, { onViolation: m => violations.push(m) });
      try {
        await ctx.addInitScript(frozenClockScript(FIXTURE_CLOCK));
        const page = await ctx.newPage();
        const diag = attachPageDiagnostics(page, { originViolations: violations });
        await page.goto(withInbox.baseUrl + REGISTRY_PAGE + fixtureQuery, { waitUntil: 'domcontentloaded', timeout: 30000 });
        await page.waitForFunction(() => typeof window.finishRender === 'function' &&
          document.querySelector('.utb-status').textContent.includes('updated 16:18') &&
          Number(document.querySelector('.utb-inbox').dataset.inboxCount) > 0);
        const sharedState = () => page.evaluate(() => ({
          working: document.querySelector('.utb-ctl-main').getAttribute('aria-label'),
          inbox: Number(document.querySelector('.utb-inbox').dataset.inboxCount),
        }));
        const exported = await page.evaluate(() => ({
          frozen: Object.isFrozen(window.CESite),
          method: Function.prototype.toString.call(window.CESite.nodes),
        }));
        assert.equal(exported.frozen, true);
        assert.equal(exported.method, [
          'nodes(markup) {',
          "      const holder = document.createElement('template');",
          '      holder.innerHTML = markup;',
          '      return holder.content;',
          '    }',
        ].join('\n'));
        const incoming = await sharedState();
        assert.equal(incoming.working, 'Agents · 10 working');
        assert.equal(incoming.inbox, needsYou.cards.length + needsYou.posts.length);
        const bar = await page.locator('[data-topbar]').elementHandle();
        await page.locator('.utb-ctl-main').focus();
        const readyBeforeDraw = await page.locator('html').getAttribute('data-ready');
        await page.evaluate(() => window.finishRender());
        await waitForPageReady(page);
        const probe = page.locator('[data-om-mount="test-component"]');
        await page.evaluate(() => window.CESite.mount(document.querySelector('[data-page-root]')));
        const draws = await probe.getAttribute('data-draws');
        const glyphs = await probe.locator('i.sg.g-ok').count();
        const text = await probe.locator('.badge > span').textContent();
        const injected = await probe.locator('script, img, [onerror]').count();
        const inertText = text === UNTRUSTED_TEXT && injected === 0;
        report.componentMount = { readyBeforeDraw, draws, glyphs, inertText };
        assert.deepEqual(await sharedState(), incoming);
        assert.equal(await bar.evaluate(node => node.isConnected), true);
        assert.equal(await page.locator('.utb-ctl-main').evaluate(node => node === document.activeElement), true);
        assert.equal(await page.locator('.utb-status span').textContent(), '41% of week used');
        assert.equal(await page.locator('.utb-status use').getAttribute('href'), '#ic-usage');
        assert.equal(await page.locator('.utb-status .sg.g-warn').count(), 1);
        if (readyBeforeDraw !== null || draws !== '1' || glyphs !== 1 || !inertText) {
          faults.push(`component registry did not render once before readiness: ${JSON.stringify(report.componentMount)}`);
        }
        note('component registry', diag.all());
      } finally { await ctx.close(); await withInbox.close(); }
    }

    // 2 + 3 · the real page at the nine screens: carried files only; the bar is 40 px at the asserted screens
    report.screens = {};
    for (const screen of SCREENS) {
      const [w, h] = screen, label = `${w}x${h}`, asserted = ASSERTED.some(([x, y]) => x === w && y === h);
      const { ctx, page, diag, requests } = await open(browser, srv.baseUrl, screen, ROUTE + fixtureQuery);
      try {
        const info = await page.evaluate(() => ({
          sheets: [...document.querySelectorAll('link[rel="stylesheet"], script[src]')].map(e => (e.getAttribute('href') || e.getAttribute('src')).replace(/^\/static\/[0-9a-f]+\/app\//, '')),
          links: [...document.querySelectorAll('[data-topbar] .utb-nav .utb-link')].map(a => a.getAttribute('href')),
          first: document.body.firstElementChild.tagName.toLowerCase() + ':' + document.body.firstElementChild.querySelector('symbol#ic-work-opt1')?.id,
          roots: document.querySelectorAll('[data-page-root]').length, touch: document.querySelector('[data-page-root]').hasAttribute('data-touch'),
          scroll: [document.documentElement.scrollWidth, window.innerWidth],
          styleTags: document.querySelectorAll('style').length,
          styles: [...document.querySelectorAll('[style]')].map(el => ({
            inTouchRoot: Boolean(el.closest('[data-page-root][data-touch]')),
            declarations: [...el.style].map(name => [name, el.style.getPropertyValue(name), el.style.getPropertyPriority(name)]),
          })),
          nativeDates: document.querySelectorAll('input[type="date"]').length, bar: document.querySelector('[data-topbar]')?.innerText.replace(/\s+/g, ' ') || null, status: document.querySelector('.utb-status')?.textContent.replace(/\s+/g, ' ').trim() || '',
          face: getComputedStyle(document.body).fontFamily,
        }));
        const where = `real page ${label}`;
        if (info.sheets.join() !== TEMPLATE_ASSETS.join()) faults.push(`${where}: sheets and scripts are ${info.sheets.join(', ')}`);
        if (info.first !== 'svg:ic-work-opt1') faults.push(`${where}: the sprite is not the first child of body (${info.first})`);
        if (info.roots !== 1) faults.push(`${where}: ${info.roots} page roots`);
        if (info.touch !== TOUCH.includes(w)) faults.push(`${where}: data-touch is ${info.touch}`);
        if (info.scroll[0] > info.scroll[1] + 1) faults.push(`${where}: the page scrolls sideways (${info.scroll.join(' > ')})`);
        const validHitCell = style => style.inTouchRoot && style.declarations.length === 4
          && style.declarations.every(([name, value, priority]) => (
            /^--hit-[trbl]$/.test(name) && /^\d+(?:\.\d+)?px$/.test(value.trim()) && !priority
          ));
        if (info.styleTags || info.styles.some(style => !validHitCell(style))) {
          faults.push(where + ': inline styles other than kit hit-cell geometry');
        }
        if (info.touch && !info.styles.some(validHitCell)) faults.push(where + ': no initialized kit hit cells');
        if (info.links.join() !== BAR_LINKS.join()) faults.push(`${where}: the bar links go to ${info.links.join(', ')}, expected ${BAR_LINKS.join(', ')}`);
        if (info.nativeDates) faults.push(`${where}: ${info.nativeDates} native date inputs`);
        if (info.status !== 'updated 16:18' || !/10 working/.test(info.bar || '')) faults.push(`${where}: the bar reads "${info.bar}" with status "${info.status}", expected updated 16:18 and 10 working`);
        const paths = requests.map(u => new URL(u).pathname);
        for (const p of paths) {
          const ok = p === ROUTE || p === '/api/om' || p === '/api/status' || PAGE_ASSETS.some(f => new RegExp(`^/static/[0-9a-f]+/app/${f.replace(/[.]/g, '\\.')}$`).test(p));
          if (!ok) faults.push(`${where}: requested ${p}, outside the template assets`);
        }
        for (const f of PAGE_ASSETS) if (!paths.some(p => p.endsWith('/app/' + f))) faults.push(`${where}: never requested ${f}`);
        note(where, diag.all());
        report.screens[label] = { requests: paths.length, bar: info.bar };
        if (asserted) {
          // Keep the sample inbox populated when measuring the bar.
          await page.evaluate(inbox => {
            window.CEUI.DEFAULTS.inbox = inbox;
            window.CESite.drawBar(document.querySelector('[data-page-root] > .page'), { working: 8, at: new Date() });
          }, needsYou);
          // The bar uses its natural height (40 mouse, 40 touch).
          const bar = page.locator('[data-topbar]');
          const natural = await bar.evaluate(el => el.getBoundingClientRect().height);
          const want = TOUCH.includes(w) ? NATURAL_BAR.touch : NATURAL_BAR.mouse;
          const tall = heightFault(natural, want);
          if (tall) faults.push(`${where}: ${tall}`);
          if (label === '1440x900') {
            // an extra row is a height fault
            await page.evaluate(() => { const b = document.querySelector('[data-topbar]'); b.style.height = '41px'; });
            const grown = await bar.evaluate(el => el.getBoundingClientRect().height);
            if (grown !== natural + 1 || !heightFault(grown, want)) faults.push(`the height check did not notice a bar one row taller (${grown} px)`);
            report.extraRowCaught = true;
          }
        }
      } finally { await ctx.close(); }
    }

    // 4 · the date picker kit cell: the carried alignment sweep, unchanged, on the nine K.<width> frames
    {
      // asynchronous: this process also serves the page
      const run = await new Promise(done => {
        const child = spawn('node', [join(HERE, 'run-checkers.mjs'), 'align', '--url', `${srv.baseUrl}/s0/cells${fixtureQuery}`]);
        let stdout = '', stderr = '';
        const timer = setTimeout(() => child.kill(), 240000);
        child.stdout.on('data', d => { stdout += d; }); child.stderr.on('data', d => { stderr += d; });
        child.on('close', status => { clearTimeout(timer); done({ status, stdout, stderr }); });
      });
      report.alignment = run.stdout.split('\n').filter(l => /controls|alignment:|faults/.test(l)).slice(-12);
      if (run.status !== 0) faults.push(`alignment sweep (align-check.mjs) failed:\n${(run.stdout + run.stderr).split('\n').slice(-30).join('\n')}`);
    }
    // 4b · the layout rules at the nine screens, in every state (closed, open, range, invalid, disabled are all on every frame)
    {
      const { ctx, page, diag } = await open(browser, srv.baseUrl, [1600, 1000], `/s0/cells${fixtureQuery}`);
      try {
        const res = await layoutFaults(page);
        note('layout', res.faults); note('layout', diag.all());
        report.layout = res.n;
        const frames = await page.evaluate(() => [...document.querySelectorAll('#app [data-frame]')].map(f => f.dataset.frame));
        if (frames.join() !== SCREENS.map(([w]) => 'K.' + w).join()) faults.push(`layout: frames are ${frames.join(', ')}`);
        if (!(res.n.controls > 100)) faults.push(`layout: only ${res.n.controls} controls were checked`);
      } finally { await ctx.close(); }
    }

    // 6 · markup safety at the adapter boundary: helpers escape validated text
    {
      const { ctx, page, diag } = await open(browser, srv.baseUrl, [1440, 900], ROUTE + fixtureQuery);
      try {
        const res = await page.evaluate(() => {
          const S = window.CESite, hostile = '"><img src=x onerror="window.__pwn=1"><b>&', out = { faults: [] }, bad = m => out.faults.push(m);
          const throwsOn = (what, fn) => { try { fn(); bad(`${what}: a hostile value was accepted`); } catch (e) { if (!(e instanceof TypeError || e instanceof RangeError)) bad(`${what}: ${e}`); } };
          const mounted = props => { const box = document.createElement('div'); document.body.append(box); const h = document.createElement('div'); h.dataset.omMount = 'datePicker'; h.dataset.omProps = JSON.stringify(props); box.append(h); S.mount(box); return box; };
          // datePicker: label, typed, invalid, help are escaped text; id, value, open, disabled are validated; nothing else is taken
          for (const [arg, pick] of [['label', b => b.querySelector('.t-date-label').textContent], ['typed', b => b.querySelector('.t-date-input').value],
            ['invalid', b => b.querySelector('.t-date-msg > span').textContent], ['help', b => b.querySelector('.t-date-help').textContent]]) {
            const box = mounted({ id: 'esc-' + arg, label: 'L', [arg]: hostile });
            if (box.querySelector('img, b, script')) bad(`datePicker ${arg}: hostile markup became elements`);
            if (pick(box) !== hostile) bad(`datePicker ${arg}: the text was changed: ${pick(box)}`);
            box.remove();
          }
          if (window.__pwn !== undefined) bad('a hostile handler ran');
          for (const arg of ['id', 'value', 'open', 'disabled']) throwsOn(`datePicker ${arg}`, () => S.pickerArgs({ id: 'x', value: '', [arg]: hostile }));
          for (const arg of ['label', 'typed', 'invalid', 'help']) throwsOn(`datePicker ${arg} not text`, () => S.pickerArgs({ id: 'x', [arg]: { toString: () => hostile } }));
          throwsOn('datePicker long text', () => S.pickerArgs({ id: 'x', label: 'a'.repeat(81) }));
          throwsOn('datePicker an unknown argument', () => S.pickerArgs({ id: 'x', onclick: hostile }));
          throwsOn('datePicker a bad date', () => S.pickerArgs({ id: 'x', value: '2026-02-31' }));
          throwsOn('datePicker year zero', () => S.pickerArgs({ id: 'x', value: '0000-01-01' }));
          throwsOn('datePicker non-leap early year', () => S.pickerArgs({ id: 'x', value: '0042-02-29' }));
          // a30: canonical early-year ISO dates (0001-0099), including non-day-01, preserve roving focus, proleptic weekday grid/labels, and 4-digit titles.
          for (const [early, wantTitle, wantCol, wantLabel, homeIso, homeLabel, endIso, endLabel] of [
            ['0042-03-15', 'Mar 0042', 5, 'Sat Mar 15, chosen', '0042-03-10', 'Mon Mar 10', '0042-03-16', 'Sun Mar 16'],
            ['0001-01-15', 'Jan 0001', 0, 'Mon Jan 15, chosen', '0001-01-15', 'Mon Jan 15, chosen', '0001-01-21', 'Sun Jan 21'],
          ]) {
            const box = mounted({ id: 'early-' + early.slice(0, 4), label: 'Booked through', value: early, open: true });
            const d = box.querySelector('[data-t-date]');
            if (d?.dataset.value !== early) bad(`datePicker early year ${early}: data-value=${d?.dataset.value}`);
            if (d?.dataset.month !== early.slice(0, 7)) bad(`datePicker early year ${early}: data-month=${d?.dataset.month}`);
            const titleText = d?.querySelector('.t-date-title')?.textContent;
            if (titleText !== wantTitle) bad(`datePicker early year ${early}: title=${titleText}, want ${wantTitle}`);
            const gridLabel = d?.querySelector('.t-date-grid')?.getAttribute('aria-label');
            if (gridLabel !== wantTitle) bad(`datePicker early year ${early}: grid aria-label=${gridLabel}, want ${wantTitle}`);
            const stops = [...d.querySelectorAll('.t-date-grid [data-t-date-day]')].filter(b => b.tabIndex === 0).map(b => b.dataset.tDateDay);
            if (JSON.stringify(stops) !== JSON.stringify([early])) bad(`datePicker early year ${early}: roving stops=${JSON.stringify(stops)}`);
            const btn = d?.querySelector(`.t-date-grid [data-t-date-day="${early}"]`);
            if (!btn) bad(`datePicker early year ${early}: missing normalized day button`);
            else {
              const td = btn.closest('td');
              if (!btn.classList.contains('is-sel') || td?.getAttribute('aria-selected') !== 'true') bad(`datePicker early year ${early}: selected state missing`);
              if (td?.cellIndex !== wantCol) bad(`datePicker early year ${early}: col=${td?.cellIndex}, want ${wantCol}`);
              if (btn.getAttribute('aria-label') !== wantLabel) bad(`datePicker early year ${early}: aria-label=${btn.getAttribute('aria-label')}, want ${wantLabel}`);
              const homeBtn = d.querySelector(`.t-date-grid [data-t-date-day="${homeIso}"]`);
              const endBtn = d.querySelector(`.t-date-grid [data-t-date-day="${endIso}"]`);
              if (homeBtn?.closest('tr') !== td?.closest('tr') || homeBtn?.closest('td')?.cellIndex !== 0 || homeBtn?.getAttribute('aria-label') !== homeLabel) {
                bad(`datePicker early year ${early}: Home cell mismatch (${homeBtn?.closest('td')?.cellIndex}, ${homeBtn?.getAttribute('aria-label')})`);
              }
              if (endBtn?.closest('tr') !== td?.closest('tr') || endBtn?.closest('td')?.cellIndex !== 6 || endBtn?.getAttribute('aria-label') !== endLabel) {
                bad(`datePicker early year ${early}: End cell mismatch (${endBtn?.closest('td')?.cellIndex}, ${endBtn?.getAttribute('aria-label')})`);
              }
            }
            box.remove();
          }
          // Year 0026 must not collide with 2026 today highlight while keeping Today footer on real today.
          {
            const box = mounted({ id: 'early-0026', label: 'Booked through', value: '0026-12-15', open: true });
            const gridLabel = box.querySelector('.t-date-grid')?.getAttribute('aria-label');
            if (gridLabel !== 'Dec 0026') bad(`datePicker early year 0026: grid aria-label=${gridLabel}, want Dec 0026`);
            const dec3 = box.querySelector('.t-date-grid [data-t-date-day="0026-12-03"]');
            if (!dec3 || dec3.classList.contains('is-today') || (dec3.getAttribute('aria-label') || '').includes('today')) {
              bad(`datePicker early year 0026-12-03 wrongly marked today: ${dec3?.className} / ${dec3?.getAttribute('aria-label')}`);
            }
            const todayBtn = box.querySelector('.t-date-ft [data-t-date-day="2026-12-03"]');
            if (!todayBtn) bad('datePicker early year 0026: Today footer button lost real today');
            box.remove();
          }
          throwsOn('datePicker an id that does not start with a letter', () => S.pickerArgs({ id: '1x' }));
          throwsOn('datePicker not an object', () => S.pickerArgs('x'));
          // dateCal: month, value and today are validated
          const cal = document.createElement('div'); cal.dataset.month = '2026-12'; cal.dataset.value = '2026-12-03';
          if (JSON.stringify(S.calArgs(cal).slice(0, 3)) !== '[2026,12,"2026-12-03"]') bad('dateCal: its arguments are wrong');
          for (const [k, v] of [['month', hostile], ['month', '2026-13'], ['month', '0000-01'], ['value', hostile], ['value', '2026-12-3']]) { const c = cal.cloneNode(); c.dataset[k] = v; throwsOn(`dateCal ${k}`, () => S.calArgs(c)); }
          // topBar: the status words are built from a whole number and an hours:minutes time; the other arguments are constants
          const ok = S.barArgs({ working: 8, at: new Date() });
          if (ok.status !== 'updated 16:18' || ok.short !== '8 working' || ok.long !== 'Agents · 8 working' || ok.active !== 'work' || ok.subject !== 'work-opt1' || 'live' in ok) bad('topBar: arguments are ' + JSON.stringify(ok));
          for (const v of ['8<img>', hostile, -1, 1.5, NaN, Infinity, undefined, {}]) throwsOn(`topBar working ${String(v).slice(0, 12)}`, () => S.barArgs({ working: v, at: new Date() }));
          throwsOn('topBar time', () => S.barArgs({ working: 1, at: new Date(NaN) }));
          if (JSON.stringify(S.barArgs({ working: null })) !== JSON.stringify({ active: 'work', subject: 'work-opt1', live: 'stale', status: 'not read', short: 'not read', long: 'Agents · not read' })) bad('topBar: the unread arguments are wrong');
          return out.faults;
        });
        note('markup safety', res);
        // typed hostile text is refused with the fixed message, as text
        const input = page.locator('#kit-d-all');
        await input.fill('"><img src=x onerror="window.__pwn=1">'); await input.press('Enter');
        const after = await page.evaluate(() => ({ img: document.querySelectorAll('.t-date img, [data-page-root] img').length, pwn: window.__pwn, invalid: document.getElementById('kit-d-all').closest('.t-date').classList.contains('is-invalid'), msg: document.querySelector('#kit-d-all-msg')?.textContent }));
        if (after.img || after.pwn !== undefined || !after.invalid || after.msg !== 'Not a date. Try Dec 3.') faults.push(`markup safety: typed hostile text: ${JSON.stringify(after)}`);
        report.markupSafety = 'per-argument tests ran';
        note('markup safety page', diag.all());
      } finally { await ctx.close(); }
    }

    // 5 · the picker, used, at a mouse width and at a touch width
    for (const screen of [[1440, 900], [411, 793]]) {
      const label = `${screen[0]}x${screen[1]}`, { ctx, page, diag } = await open(browser, srv.baseUrl, screen, ROUTE + fixtureQuery);
      try {
        const D = id => page.locator(`.t-date:has(#${id})`);
        const state = id => page.evaluate(i => { const d = document.getElementById(i).closest('.t-date'); return { value: d.dataset.value, text: document.getElementById(i).value, open: !d.querySelector('.t-date-cal').hidden, invalid: d.classList.contains('is-invalid'), clear: !d.querySelector('[data-t-date-clear]').hidden }; }, id);
        const eq = (what, got, want) => { if (JSON.stringify(got) !== JSON.stringify(want)) faults.push(`picker ${label}: ${what}: ${JSON.stringify(got)}, expected ${JSON.stringify(want)}`); };
        eq('open at start', (await state('kit-d-open')).open, true);
        await D('kit-d-all').locator('[data-t-date-toggle]').click();
        eq('a second picker closes the first', [(await state('kit-d-all')).open, (await state('kit-d-open')).open], [true, false]);
        await D('kit-d-all').locator('[data-t-date-day="2026-12-05"]').click();
        eq('a chosen day', await state('kit-d-all'), { value: '2026-12-05', text: 'Dec 5', open: false, invalid: false, clear: true });
        await D('kit-d-all').locator('[data-t-date-clear]').click();
        eq('clear shows All', await state('kit-d-all'), { value: '', text: 'All', open: false, invalid: false, clear: false });
        await D('kit-d-chosen').locator('[data-t-date-toggle]').click();
        await D('kit-d-chosen').locator('[data-t-date-nav="1"]').click();
        eq('month arrow', await D('kit-d-chosen').locator('.t-date-title').innerText(), 'Jan 2027');
        await page.keyboard.press('Escape');
        eq('escape closes', (await state('kit-d-chosen')).open, false);
        await D('kit-d-invalid').locator('input').fill('Dec 9'); await D('kit-d-invalid').locator('input').press('Enter');
        eq('typed text is read', await state('kit-d-invalid'), { value: '2026-12-09', text: 'Dec 9', open: false, invalid: false, clear: true });
        await D('kit-d-invalid').locator('input').fill('Foo 99'); await D('kit-d-invalid').locator('input').press('Enter');
        eq('typed nonsense is refused', (await state('kit-d-invalid')).invalid, true);
        await D('kit-d-from').locator('[data-t-date-toggle]').click();
        await D('kit-d-from').locator('[data-t-date-nav="1"]').click();
        await D('kit-d-from').locator('[data-t-date-day="2026-12-09"]').click();
        eq('a range keeps its order', [(await state('kit-d-from')).value, (await state('kit-d-to')).value], ['2026-12-09', '2026-12-09']);
        eq('a disabled picker does not open', await D('kit-d-disabled').locator('[data-t-date-toggle]').isDisabled(), true);
        eq('no native date input', await page.locator('input[type="date"]').count(), 0);
        // by keyboard alone: the grid is one tab stop, the arrows move the day (across months), focus survives every redraw, Enter chooses
        const title = () => D('kit-d-all').locator('.t-date-title').innerText();
        const onDay = () => page.evaluate(() => { const a = document.activeElement; return a && a.matches('.t-date-grid [data-t-date-day]') ? a.dataset.tDateDay : null; });
        const stops = () => page.evaluate(() => [...document.querySelectorAll('#kit-d-all-cal .t-date-grid [data-t-date-day]')].filter(b => b.tabIndex === 0).map(b => b.dataset.tDateDay));
        const press = async (key, n = 1) => { for (let i = 0; i < n; i++) await page.keyboard.press(key); };
        await D('kit-d-all').locator('[data-t-date-toggle]').focus(); await press('Enter');
        eq('Enter opens the calendar', (await state('kit-d-all')).open, true);
        for (let i = 0; i < 6 && !(await onDay()); i++) await press('Tab');
        eq('Tab reaches the grid on its one day', [await onDay(), await stops()], ['2026-12-03', ['2026-12-03']]);
        await press('ArrowDown', 4);
        eq('four weeks down', [await onDay(), await title()], ['2026-12-31', 'Dec 2026']);
        await press('ArrowRight');
        eq('forward over the month end', [await onDay(), await title(), await stops()], ['2027-01-01', 'Jan 2027', ['2027-01-01']]);
        await press('PageUp');
        eq('a month back', [await onDay(), await title(), await stops()], ['2026-12-01', 'Dec 2026', ['2026-12-01']]);
        await press('ArrowLeft');
        eq('back over the month start', [await onDay(), await title(), await stops()], ['2026-11-30', 'Nov 2026', ['2026-11-30']]);
        await press('Home'); await press('End');
        eq('end of the week crosses the month', [await onDay(), await title()], ['2026-12-06', 'Dec 2026']);
        await press('Enter');
        eq('Enter chooses the focused day', await state('kit-d-all'), { value: '2026-12-06', text: 'Dec 6', open: false, invalid: false, clear: true });
        eq('focus returns to the calendar button', await page.evaluate(() => document.activeElement.hasAttribute('data-t-date-toggle')), true);
        // the help text stays the picker's description through refusing, choosing and clearing (one element per id)
        await page.evaluate(() => {
          const box = document.createElement('div');
          const help = 'Pick a day or type Mon D';
          for (const props of [
            { id: 'kit-help', label: 'Help', help },
            { id: 'kit-help-invalid', label: 'Invalid with help', help, typed: 'Foo 99', invalid: 'Use Mon D' },
          ]) {
            const slot = document.createElement('div');
            slot.dataset.omMount = 'datePicker';
            slot.dataset.omProps = JSON.stringify(props);
            box.append(slot);
          }
          document.querySelector('.kit-pop-room').prepend(box);
          window.CESite.mount(box);
        });
        const described = id => page.evaluate(id => {
          const input = document.getElementById(id), ref = input.getAttribute('aria-describedby'), els = ref ? document.querySelectorAll(`[id="${ref}"]`) : [];
          return { ref, n: els.length, text: els[0] ? els[0].textContent : null, invalid: input.getAttribute('aria-invalid') };
        }, id ?? 'kit-help');
        const helped = { ref: 'kit-help-help', n: 1, text: 'Pick a day or type Mon D', invalid: null };
        eq('help describes the field', await described(), helped);
        await D('kit-help').locator('input').fill('Foo 99'); await D('kit-help').locator('input').press('Enter');
        eq('a refusal is described by its message', await described(), { ref: 'kit-help-msg', n: 1, text: 'Not a date. Try Dec 3.', invalid: 'true' });
        await D('kit-help').locator('input').fill('Dec 9'); await D('kit-help').locator('input').press('Enter');
        eq('a valid word brings the help back', await described(), helped);
        await D('kit-help').locator('[data-t-date-toggle]').click(); await D('kit-help').locator('[data-t-date-day="2026-12-12"]').click();
        eq('a chosen day keeps the help', [(await state('kit-help')).value, await described()], ['2026-12-12', helped]);
        await D('kit-help').locator('[data-t-date-clear]').click();
        eq('clearing keeps the help', [(await state('kit-help')).value, await described()], ['', helped]);
        eq('an initially invalid field is described by its error', await described('kit-help-invalid'),
          { ref: 'kit-help-invalid-msg', n: 1, text: 'Use Mon D', invalid: 'true' });
        await D('kit-help-invalid').locator('input').fill('Dec 9');
        await D('kit-help-invalid').locator('input').press('Enter');
        eq('correcting an initially invalid field restores its help', await described('kit-help-invalid'),
          { ...helped, ref: 'kit-help-invalid-help' });
        await D('kit-d-invalid').locator('input').fill('Dec 9'); await D('kit-d-invalid').locator('input').press('Enter');
        eq('a field with no help has no description once valid', await page.evaluate(() => document.getElementById('kit-d-invalid').getAttribute('aria-describedby')), null);
        // early-year non-day-01 keyboard navigation: roving focus starts on chosen day, Home/End align with proleptic weekdays.
        await page.evaluate(() => {
          const box = document.createElement('div');
          box.id = 'kit-early-box';
          const slot = document.createElement('div');
          slot.dataset.omMount = 'datePicker';
          slot.dataset.omProps = JSON.stringify({ id: 'kit-early-0042', label: 'Booked through', value: '0042-03-15' });
          box.append(slot);
          document.querySelector('.kit-pop-room').prepend(box);
          window.CESite.mount(box);
        });
        const earlyStops = () => page.evaluate(() => [...document.querySelectorAll('#kit-early-0042-cal .t-date-grid [data-t-date-day]')].filter(b => b.tabIndex === 0).map(b => b.dataset.tDateDay));
        const activeCell = () => page.evaluate(() => {
          const a = document.activeElement;
          return a && a.matches('.t-date-grid [data-t-date-day]') ? { day: a.dataset.tDateDay, col: a.closest('td').cellIndex, label: a.getAttribute('aria-label') } : null;
        });
        const earlyGridLabel = () => D('kit-early-0042').locator('.t-date-grid').getAttribute('aria-label');
        await D('kit-early-0042').locator('[data-t-date-toggle]').focus(); await press('Enter');
        for (let i = 0; i < 6 && !(await onDay()); i++) await press('Tab');
        eq('early-year non-day-01 Tab reaches chosen day', [await activeCell(), await earlyStops(), await D('kit-early-0042').locator('.t-date-title').innerText(), await earlyGridLabel()],
          [{ day: '0042-03-15', col: 5, label: 'Sat Mar 15, chosen' }, ['0042-03-15'], 'Mar 0042', 'Mar 0042']);
        await press('PageDown');
        eq('early-year PageDown updates title and grid aria-label', [await activeCell(), await D('kit-early-0042').locator('.t-date-title').innerText(), await earlyGridLabel()],
          [{ day: '0042-04-15', col: 1, label: 'Tue Apr 15' }, 'Apr 0042', 'Apr 0042']);
        await press('PageUp');
        eq('early-year PageUp restores title and grid aria-label', [await activeCell(), await D('kit-early-0042').locator('.t-date-title').innerText(), await earlyGridLabel()],
          [{ day: '0042-03-15', col: 5, label: 'Sat Mar 15, chosen' }, 'Mar 0042', 'Mar 0042']);
        await press('Home');
        eq('early-year Home reaches Mon in same row', [await activeCell(), await earlyStops()],
          [{ day: '0042-03-10', col: 0, label: 'Mon Mar 10' }, ['0042-03-10']]);
        await press('End');
        eq('early-year End reaches Sun in same row', [await activeCell(), await earlyStops()],
          [{ day: '0042-03-16', col: 6, label: 'Sun Mar 16' }, ['0042-03-16']]);
        await press('ArrowRight');
        eq('early-year ArrowRight crosses to next Mon', await activeCell(), { day: '0042-03-17', col: 0, label: 'Mon Mar 17' });
        await press('Enter');
        eq('early-year Enter chooses focused day', await state('kit-early-0042'), { value: '0042-03-17', text: 'Mar 17', open: false, invalid: false, clear: true });
        await page.evaluate(() => document.getElementById('kit-early-box')?.remove());
        note(`picker ${label}`, diag.all());
      } finally { await ctx.close(); }
    }

    // 5b · an empty picker, and clearing, show the China month of the page's clock, not the carried helper's fixed month
    {
      const clock = { ...FIXTURE_CLOCK, display: '04:00', label: 'Mon 1 Mar 04:00', iso: '2027-02-28T20:00:00Z', epochMs: Date.parse('2027-02-28T20:00:00Z') };
      const { ctx, page, diag } = await open(browser, srv.baseUrl, [1440, 900], ROUTE + fixtureQuery, clock);
      try {
        const D = id => page.locator(`.t-date:has(#${id})`);
        const month = id => page.evaluate(i => document.getElementById(i).closest('.t-date').dataset.month, id);
        const eq = (what, got, want) => { if (JSON.stringify(got) !== JSON.stringify(want)) faults.push(`picker in March 2027: ${what}: ${JSON.stringify(got)}, expected ${JSON.stringify(want)}`); };
        eq('the clock is China March 1 (UTC is still Feb 28)', await page.evaluate(() => new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Shanghai' }).format(new Date())), '2027-03-01');
        eq('the empty pickers are on March', [await month('kit-d-all'), await month('kit-d-invalid')], ['2027-03', '2027-03']);
        await D('kit-d-all').locator('[data-t-date-toggle]').click();
        eq('All opens on the current China month', await D('kit-d-all').locator('.t-date-title').innerText(), 'Mar 2027');
        eq('today is marked', await D('kit-d-all').locator('.is-today').getAttribute('data-t-date-day'), '2027-03-01');
        await D('kit-d-all').locator('[data-t-date-nav="1"]').click();
        await D('kit-d-all').locator('[data-t-date-day="2027-04-05"]').click();
        eq('a day in April', [(await state0(page, 'kit-d-all')), await month('kit-d-all')], [{ value: '2027-04-05', text: 'Apr 5' }, '2027-04']);
        await D('kit-d-all').locator('[data-t-date-clear]').click();
        await D('kit-d-all').locator('[data-t-date-toggle]').click();
        eq('clearing goes back to the current China month', [await month('kit-d-all'), await D('kit-d-all').locator('.t-date-title').innerText()], ['2027-03', 'Mar 2027']);
        eq('the chosen pickers keep their own month', await month('kit-d-chosen'), '2026-12');
        note('picker in March 2027', diag.all());
      } finally { await ctx.close(); }
    }
  } finally {
    await browser.close(); await srv.close();
  }
  report.faults = faults.length;
  return { faults, report };
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const args = process.argv.slice(2), flag = n => { const i = args.indexOf(n); return i >= 0 ? args[i + 1] : null; };
  if (args[0] === 'serve') {
    const srv = await startServer({ env: { ...process.env, [FIXTURE_ENV_VAR]: 'test' }, port: Number(flag('--port') || 0) });
    console.log(`${srv.baseUrl}${ROUTE}?fixture=${FIXTURE_VERSION}`);
  } else if (args[0] === 'proof') {
    const { faults, report } = await proof();
    console.log(JSON.stringify(report, null, 1));
    if (faults.length) { console.log(`${faults.length} faults:\n${faults.slice(0, 80).join('\n')}`); process.exit(1); }
    console.log(`S0 proof: clock ${FIXTURE_CLOCK.label}, all checks passed`);
  } else {
    console.error('usage: node tests/ui/s0.mjs proof | serve [--port N]');
    process.exit(2);
  }
}
