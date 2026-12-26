// Guarded Chromium proof for Renovation Slice A (#788: /agents and /agents/<id>).
// Verifies:
//   - sweep:          9-screen layout, 0.5 px alignment, C23 served face (CDP), D76 order, I8 & I11
//   - maps:           the served map at 9 screens and 5 fleets: every agent, height within its budget, newest log row
//   - real-live:      real App.route + production CSP/session + real App.api_om_comms_stream SSE + real
//                     board._page_agents() & CommsTailer/live_roster() proofs (encoded cold load, Back/Forward
//                     drawer-before-relayout, held cross-document Back fencing, folded recipient, silent/fallback
//                     marks, empty board, explicit Reload, 4-page working count)
//   - restart-expiry: first paint while Agents is held, persisted install restart and genuine expiry
import assert from 'node:assert/strict';
import { compactTouchLayout } from './compact-layout.mjs';
import { createHash } from 'node:crypto';
import { execFileSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { createServer, request as httpRequest } from 'node:http';
import { extname, join } from 'node:path';
import { createInterface } from 'node:readline';
import { checkPageAlignment } from './live-alignment.mjs';
import {
  AGENT_MAP_CASES, ASSERTED_SCREENS, FIXTURE_CLOCK, FIXTURES_DIR, REPO_ROOT, STATIC_DIR,
  assertLoopbackUrl, attachPageDiagnostics, chromiumExecutable, createGuardedContext,
  frozenClockScript, isRegularFile, loadPlaywright, waitForPageReady,
} from './harness.mjs';

const VIEWPORTS_9 = Object.freeze([
  [3440, 1440], [2560, 1440], [1920, 1080], [1440, 900],
  [1024, 768], [768, 1024], [750, 665], [411, 793], [390, 844],
]);
const TOUCH_WIDTHS = new Set([390, 411, 750, 768]);
const MIME = {
  '.css': 'text/css; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.svg': 'image/svg+xml; charset=utf-8',
  '.woff2': 'font/woff2',
  '.png': 'image/png',
};

function loadServerBundle() {
  const py = [
    'import json, sys',
    'sys.path.insert(0, "kit/lib")',
    'from ce_browser_ui import server',
    'assets = server.Assets()',
    'dashboard_html = assets.page(server.DASHBOARD_PAGE, "test-csrf-token", "j3w1@example.com").decode("utf-8")',
    'agents_html = assets.page(server.AGENTS_PAGE, "test-csrf-token", "j3w1@example.com").decode("utf-8")',
    'releases_html = assets.page(server.RENOVATION_ROUTES["/releases"], "test-csrf-token", "j3w1@example.com").decode("utf-8")',
    'steps_html = assets.page(server.RENOVATION_ROUTES["/steps"], "test-csrf-token", "j3w1@example.com").decode("utf-8")',
    'print(json.dumps({"prefix": assets.prefix, "dashboardHtml": dashboard_html, "agentsHtml": agents_html, "releasesHtml": releases_html, "stepsHtml": steps_html}))',
  ].join('\n');
  return JSON.parse(execFileSync('python3', ['-c', py], { cwd: REPO_ROOT, encoding: 'utf8', maxBuffer: 16 * 1024 * 1024 }));
}

function isAgentsRoute(pathname) {
  const py = [
    'import json, sys',
    'sys.path.insert(0, "kit/lib")',
    'from ce_browser_ui import server',
    'p = sys.argv[1]',
    'print(json.dumps(p == server.AGENTS_ROUTE or server.is_agents_path(p)))',
  ].join('\n');
  return JSON.parse(execFileSync('python3', ['-c', py, pathname], { cwd: REPO_ROOT, encoding: 'utf8' }));
}

function loadRealCommsSamples() {
  const py = [
    'import json, sys',
    'sys.path.insert(0, "tests")',
    'from test_browser_ui_agents import agents_comms_samples',
    'print(json.dumps(agents_comms_samples()))',
  ].join('\n');
  return JSON.parse(execFileSync('python3', ['-c', py], { cwd: REPO_ROOT, encoding: 'utf8' }));
}

function fixtureStateSince(since, st) {
  if (!since || st === 'unknown') return '';
  if (typeof since === 'string' && /^\d{2}:\d{2}$/.test(since)) {
    const day = since <= FIXTURE_CLOCK.display ? '2026-12-03' : '2026-12-02';
    return `${day}T${since}:00+08:00`;
  }
  return since;
}

function flattenFixtureFleet(fleet, includeConcierge = false) {
  const rows = [];
  const walk = (n, parentId, repoName) => {
    const project = n.role === 'lead' ? n.title : repoName;
    const stateSince = fixtureStateSince(n.since, n.st);
    rows.push({
      node: n.id,
      role: n.role,
      title: n.title,
      project: project || '',
      parent: parentId || '',
      prov: n.prov || '',
      agent: n.prov || '',
      model: n.model || '',
      effort: n.effort || '',
      pool: n.pool || '',
      st: n.st,
      status: n.st,
      ...(stateSince ? { state_since: stateSince } : {}),
      terminal: n.id === 'wk-750b' ? 'term_7a4c9e12…' : '',
      issue: n.issue || '',
      ln: n.ln,
      job: n.job === true,
      ...(n.source ? { model_source: n.source } : {}),
      ...(n.routeDispatch ? { route_dispatch_id: 'ctx_fixture_' + n.id } : {}),
      ...(Array.isArray(n.routeSkips) ? { route_skips: n.routeSkips } : {}),
      ...(n.health === 'absent' ? {
        seat_absence: {
          absent: true, recorded_state: 'running',
          observed_at: '2026-12-03T16:15:00+08:00', fresh_until: '2026-12-03T16:25:00+08:00',
        },
      } : {}),
      ...(n.fb ? { fb: n.fb, req: n.req } : {}),
      ...(n.silent ? { silent: n.silent, lastOut: n.lastOut } : {}),
    });
    for (const k of n.kids || []) walk(k, n.id, project);
  };
  walk(fleet.director, '', '');
  if (includeConcierge && fleet.concierge) walk(fleet.concierge, 'director', '');
  for (const g of [fleet.analysts, fleet.scouts, fleet.leads]) {
    for (const n of g || []) walk(n, 'director', '');
  }
  return rows;
}

function buildBoardPayload(agentsRows, { work = [], steps = [], build = {} } = {}) {
  return {
    ok: true,
    snapshot: 'fresh',
    board: {
      agents: agentsRows,
      work,
      steps,
      releases: [],
      build: [{ snapshot_at: FIXTURE_CLOCK.iso, records_at: FIXTURE_CLOCK.iso, stale: false, ...build }],
    },
  };
}

async function startProofServer(bundle, initialTab, boardFixture) {
  const state = {
    tab: initialTab,
    agentsStatus: 200,
    agentsGate: null,
    previewsRequests: 0,
  };
  const srv = createServer(async (req, res) => {
    const url = new URL(req.url, 'http://127.0.0.1');
    const { pathname, searchParams } = url;
    if (pathname === '/api/status' && req.method === 'GET') {
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ ok: true, stop_control: { available: true, stopped: false } }));
      return;
    }
    if (pathname === '/api/previews') {
      state.previewsRequests++;
      res.writeHead(500, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ error: 'unexpected previews fetch' }));
      return;
    }
    if (pathname === '/api/om') {
      const view = searchParams.get('view');
      if (view === 'agents') {
        if (state.agentsGate) await state.agentsGate;
        if (state.agentsStatus !== 200) {
          res.writeHead(state.agentsStatus, { 'Content-Type': 'application/json' });
          res.end(JSON.stringify({ ok: false }));
          return;
        }
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ ok: true, tab: state.tab }));
        return;
      }
      if (view === 'board') {
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify(buildBoardPayload(state.tab.agents || [], boardFixture)));
        return;
      }
      if (view === 'answers') {
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ ok: true, coverage: 'complete', answers: [] }));
        return;
      }
    }
    if (pathname === '/') {
      res.writeHead(200, {
        'Content-Type': 'text/html; charset=utf-8',
        'Content-Security-Policy': "default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:;",
      });
      res.end(bundle.dashboardHtml);
      return;
    }
    if (pathname === '/releases') {
      res.writeHead(200, {
        'Content-Type': 'text/html; charset=utf-8',
        'Content-Security-Policy': "default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:;",
      });
      res.end(bundle.releasesHtml);
      return;
    }
    if (pathname === '/steps') {
      res.writeHead(200, {
        'Content-Type': 'text/html; charset=utf-8',
        'Content-Security-Policy': "default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:;",
      });
      res.end(bundle.stepsHtml);
      return;
    }
    if (pathname.startsWith(bundle.prefix + 'app/')) {
      const rel = pathname.slice((bundle.prefix + 'app/').length);
      const file = join(STATIC_DIR, rel);
      if (!isRegularFile(file)) {
        res.writeHead(404, { 'Content-Type': 'text/plain' });
        res.end('Missing static file: ' + rel);
        return;
      }
      res.writeHead(200, { 'Content-Type': MIME[extname(file)] || 'application/octet-stream' });
      res.end(readFileSync(file));
      return;
    }
    if (isAgentsRoute(pathname)) {
      res.writeHead(200, {
        'Content-Type': 'text/html; charset=utf-8',
        'Content-Security-Policy': "default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:;",
      });
      res.end(bundle.agentsHtml);
      return;
    }
    res.writeHead(404, { 'Content-Type': 'text/plain' });
    res.end('Not found');
  });
  await new Promise(resolve => srv.listen(0, '127.0.0.1', resolve));
  const { port } = srv.address();
  const baseUrl = `http://127.0.0.1:${port}`;
  assertLoopbackUrl(baseUrl);
  return {
    baseUrl,
    state,
    async close() {
      await new Promise(resolve => srv.close(resolve));
    },
  };
}

async function openServedPage(browser, baseUrl, path, {
  width, height, touch = false, reducedMotion = 'no-preference', clock = false,
  readySelector = '.am3 .am3-n', beforeReady,
} = {}) {
  const violations = [];
  const ctx = await createGuardedContext(browser, baseUrl, {
    viewport: { width, height },
    hasTouch: touch,
    isMobile: touch,
    deviceScaleFactor: 1,
    reducedMotion,
  }, { onViolation: v => violations.push(v) });
  const page = await ctx.newPage();
  // The offline guard buffers HTTP responses. Exercise the live controller with
  // the EventSource interface and real writer messages without opening browser sockets.
  await page.addInitScript(() => {
    window.__agentsStreams = [];
    window.EventSource = class extends EventTarget {
      static CONNECTING = 0;
      static OPEN = 1;
      static CLOSED = 2;

      constructor(url) {
        super();
        this.url = url;
        this.readyState = EventSource.CONNECTING;
        window.__agentsStreams.push(this);
        queueMicrotask(() => {
          if (this.readyState !== EventSource.CONNECTING) return;
          this.readyState = EventSource.OPEN;
          this.onopen?.(new Event('open'));
        });
      }

      close() {
        this.readyState = EventSource.CLOSED;
        sessionStorage.setItem('agents-proof-stream-closed', this.url);
      }
    };
  });
  if (clock) await page.clock.install({ time: FIXTURE_CLOCK.epochMs });
  else await page.addInitScript(frozenClockScript());
  const diag = attachPageDiagnostics(page, { originViolations: violations });
  await page.goto(baseUrl + path, { waitUntil: 'domcontentloaded' });
  await beforeReady?.(page);
  await waitForPageReady(page);
  await page.locator(readySelector).first().waitFor({ timeout: 10000 });
  return { ctx, page, diag };
}

async function checkServedFaceI8I11(ctx, page, route, { width, height, touch, requireMarks = false }) {
  const issues = [];
  const label = `${route} ${width}x${height}`;

  const measured = await page.evaluate(({ isTouch, requireMarks }) => {
    const out = {
      loadedFonts: [...document.fonts].filter(f => f.status === 'loaded').map(f => f.family),
      i8Faults: [],
      i11Faults: [],
      cardsCount: 0,
      hasDrawer: false,
      hasCloseBtn: false,
    };
    const area = el => el.getBoundingClientRect();
    const visible = el => {
      const r = area(el);
      return r.width > 0 && r.height > 0 && getComputedStyle(el).visibility === 'visible';
    };

    // Card controls check
    const cards = [...document.querySelectorAll('.am3 .am3-n')].filter(visible);
    out.cardsCount = cards.length;
    const drw = document.querySelector('[data-am-drawer]');
    out.hasDrawer = Boolean(drw && visible(drw));
    const closeBtn = document.querySelector('[data-am-close]');
    out.hasCloseBtn = Boolean(closeBtn && visible(closeBtn));

    // I8: badges/status short (<= 4 words, no detail after : or ;, single-line, shape glyph) & no kit part inside running text.
    const badges = [...document.querySelectorAll('.badge, .st, .am3 [data-health], [data-route-mark]')].filter(visible);
    if (requireMarks) {
      for (const selector of ['.am3 [data-health="absent"]', '.am3 [data-route-mark="fallback"]', '.am3 [data-route-mark="silent"]']) {
        if (!badges.some(b => b.matches(selector))) out.i8Faults.push(`I8 measured no mark for ${selector}`);
      }
    }
    for (const b of badges) {
      const words = (b.textContent || '').trim();
      const bare = words
        .replace(/\b(?:(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) )?\d{1,2}:\d{2}\b/g, ' ')
        .replace(/\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) \d{1,2}\b/g, ' ')
        .trim();
      const wc = bare.split(/\s+/).filter(Boolean).length;
      const r = area(b);
      if (wc > 4 || /[:;]/.test(bare) || r.height > 26 || b.scrollWidth > b.clientWidth + 1) {
        out.i8Faults.push(`I8 badge/status "${words}" (words=${wc}, h=${r.height.toFixed(1)}, sw=${b.scrollWidth}/${b.clientWidth})`);
      }
      if (!b.querySelector('.sg[aria-hidden="true"]')) {
        out.i8Faults.push(`I8 status "${words}" missing .sg[aria-hidden="true"]`);
      }
    }
    const wordmarks = [...document.querySelectorAll('.am3 .rt, [data-am-drawer] .prov-title')]
      .filter(el => el.dataset.identity && visible(el));
    for (const mark of wordmarks) {
      const icon = mark.querySelector('svg[aria-hidden="true"] path');
      if (!icon || area(mark).height > 26 || mark.scrollWidth > mark.clientWidth + 1
          || parseFloat(getComputedStyle(mark).fontSize) < 12) {
        out.i8Faults.push(`I8 provider wordmark "${mark.textContent.trim()}" (${mark.dataset.identity})`);
      }
    }
    if (drw && !wordmarks.length) out.i8Faults.push('I8 measured no provider wordmarks in the drawer');
    const kitParts = [...document.querySelectorAll('.badge, .st, .btn, .chip')].filter(visible);
    for (const part of kitParts) {
      const textSibling = [...(part.parentElement?.childNodes || [])].some(
        n => n.nodeType === Node.TEXT_NODE && n.textContent.trim().length > 0,
      );
      if (part.closest('p') || textSibling) {
        out.i8Faults.push(`I8 kit part "${(part.textContent || part.getAttribute('aria-label') || '').trim().slice(0, 24)}" inside running text`);
      }
    }

    // I11 and D90: compact kit sizes apply to both pointers.
    const controls = [...document.querySelectorAll(
      '.sub-tab, .utb .btn, .drw .btn, .seg.sm button, .am-legend > summary',
    )].filter(visible);
    if (!controls.some(c => c.matches('.am-legend > summary'))) out.i11Faults.push('I11 measured no Legend disclosure');
    for (const c of controls) {
      const r = area(c);
      const cs = getComputedStyle(c);
      const isTab = c.classList.contains('sub-tab');
      const isSeg = c.matches('.seg.sm button');
      const isIcon = c.matches('.ibtn, .utb-ctl-dd, .utb-inbox, .utb-more');
      const isLegend = c.matches('.am-legend > summary');
      const isSm = c.classList.contains('sm');
      // v3.2.8 (#884): the pinned legend summary wraps its metadata onto a second 12 px line where it cannot fit,
      // as the approved 411 frames draw it. The base stays 24 px; only an observed second line adds 12 px.
      let legendLines = 1;
      if (isLegend) {
        const meta = c.querySelector('.sum-r');
        const range = document.createRange();
        if (meta) range.selectNodeContents(meta);
        legendLines = meta ? new Set([...range.getClientRects()].filter(q => q.width > 0).map(q => Math.round(q.top))).size : 1;
        if (legendLines < 1 || legendLines > 2) out.i11Faults.push(`I11 Legend metadata draws ${legendLines} lines (1 or 2)`);
      }
      const wantH = isSeg || isSm ? 22 : 24 + (isLegend ? 12 * (Math.min(Math.max(legendLines, 1), 2) - 1) : 0);
      if (Math.abs(r.height - wantH) > 1.0) {
        out.i11Faults.push(`I11 height ${c.className || 'Legend'}: ${r.height.toFixed(1)}px != ${wantH}px`);
      }
      const frameWidth = c.closest('.vp').clientWidth;
      const wantPad = isTab ? (frameWidth < 600 && c.closest('.d10-tabs') && getComputedStyle(c.querySelector('.tw') || c).display === 'none' ? 4 : 8)
        : isLegend ? 12
        : c.matches('.ibtn.sm') ? 7
        : c.matches('.ibtn') ? 0
        : isIcon || c.matches(".utb .btn") ? null : isSm ? 7 : 8;
      if (wantPad !== null) {
        for (const side of ['paddingLeft', 'paddingRight']) {
          if (Math.abs(parseFloat(cs[side]) - wantPad) > 0.6) {
            out.i11Faults.push(`I11 ${side} ${c.className || 'Legend'}: ${cs[side]} != ${wantPad}px`);
          }
        }
      }
      if (c.matches('.ibtn') && Math.abs(r.width - wantH) > 1.0) {
        out.i11Faults.push(`I11 icon width ${c.className}: ${r.width.toFixed(1)}px != ${wantH}px`);
      }
    }
    return out;
  }, { isTouch: touch, requireMarks });

  if (touch) {
    const compact = await compactTouchLayout(page, { root: '[data-page-root]' });
    if (!compact.n.controls) issues.push(label + ': no touch controls measured');
    issues.push(...compact.faults);
  }
  if (!measured.loadedFonts.some(f => /CE Source Code Pro|Source ?Code/i.test(f))) {
    issues.push(`${label} C23: served face not loaded (${JSON.stringify(measured.loadedFonts)})`);
  }
  if (measured.cardsCount === 0) issues.push(`${label}: zero visible .am3-n cards`);
  if (route !== '/agents' && (!measured.hasDrawer || !measured.hasCloseBtn)) {
    issues.push(`${label}: detail drawer or close button not visible`);
  }
  for (const f of measured.i8Faults) issues.push(`${label}: ${f}`);
  for (const f of measured.i11Faults) issues.push(`${label}: ${f}`);

  // C23 CDP rendered font verification on real map, bar, and drawer text nodes.
  const cdp = await ctx.newCDPSession(page);
  try {
    await cdp.send('DOM.enable');
    await cdp.send('CSS.enable');
    const { root } = await cdp.send('DOM.getDocument');
    const selectors = route === '/agents'
      ? ['.am3-n .ct', '.am3-sum b']
      : ['.am3-n .ct', '.am3-sum b', '[data-am-drawer] h3 .kr'];
    for (const sel of selectors) {
      const { nodeId } = await cdp.send('DOM.querySelector', { nodeId: root.nodeId, selector: sel });
      if (!nodeId) {
        issues.push(`${label} C23: missing selector ${sel}`);
        continue;
      }
      const { fonts } = await cdp.send('CSS.getPlatformFontsForNode', { nodeId });
      const top = [...(fonts || [])].sort((a, b) => b.glyphCount - a.glyphCount)[0];
      if (!top || !top.isCustomFont || !/Source ?Code/i.test(top.familyName)) {
        issues.push(`${label} C23: ${sel} drawn in ${JSON.stringify(fonts)} instead of served face`);
      }
    }
  } finally {
    await cdp.detach();
  }
  return issues;
}

async function cmdSweep() {
  const bundle = loadServerBundle();
  const fx = JSON.parse(readFileSync(join(FIXTURES_DIR, 'fixtures.json'), 'utf8'));
  const srv = await startProofServer(bundle, fixtureTab(fx, 17));
  const { chromium } = loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable(), headless: true });
  const faults = [];
  try {
    for (const [width, height] of VIEWPORTS_9) {
      const touch = TOUCH_WIDTHS.has(width);
      for (const route of ['/agents', '/agents/wk-750b']) {
        const { ctx, page, diag } = await openServedPage(browser, srv.baseUrl, route, { width, height, touch });
        try {
          const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
          if (overflow > 1) faults.push(`${route} ${width}x${height}: horizontal overflow ${overflow}`);
          const order = await page.evaluate(() => {
            const map = document.querySelector('.am3')?.getBoundingClientRect();
            const log = document.querySelector('[data-am-log]')?.getBoundingClientRect();
            const leg = document.querySelector('.am-legend')?.getBoundingClientRect();
            return map && log && leg && map.top < log.top && log.top < leg.top;
          });
          if (!order) faults.push(`${route} ${width}x${height}: D76 order map->log->legend failed`);
          const faceI8I11 = await checkServedFaceI8I11(ctx, page, route, { width, height, touch });
          for (const f of faceI8I11) faults.push(f);
          const align = await checkPageAlignment(page);
          for (const f of align.faults || []) faults.push(`${route} ${width}x${height} align: ${f}`);
          for (const d of diag.all()) faults.push(`${route} ${width}x${height} diag: ${d}`);
        } finally {
          await ctx.close();
        }
      }
    }
    if (srv.state.previewsRequests !== 0) faults.push(`unexpected /api/previews reads: ${srv.state.previewsRequests}`);
  } finally {
    await browser.close();
    await srv.close();
  }
  console.log(JSON.stringify({ subcommand: 'sweep', faults }));
  if (faults.length) process.exit(1);
}

function fixtureTab(fx, size, includeConcierge = false) {
  return {
    agents: flattenFixtureFleet(fx.agents[size], includeConcierge),
    work: [], issue_names: fx.issueNames, log: fx.agentLog,
    build: { snapshot_at: FIXTURE_CLOCK.iso, stale: false },
  };
}

function modelsBoardFixture(fx) {
  const [card, step] = fx.needsYou.cards;
  const lastShipped = fx.dashboard.shipped14.at(-1);
  const train = lastShipped.length >= 4 ? lastShipped[2] : 0;
  const shipped = lastShipped.length >= 4 ? lastShipped[3] : (lastShipped[2] ?? 0);
  return {
    // Supply writer-shaped inputs for the fixed v3.2.4 reference tab counts.
    work: Array.from({ length: 29 }, (_, i) => ({ id: `fixture-work-${i}`, status: 'working' })),
    steps: [{
      id: '750-orca-update',
      title: step.title,
      status: 'open',
      parts: fx.steps.step750.find(part => part.kind === 'instruction').steps.map(text => ({ kind: 'instruction', text })),
    }],
    build: {
      needs_you: {
        coverage: 'complete',
        posts: fx.needsYou.posts,
        cards: [{ kind: 'question', title: card.title, opened_at: FIXTURE_CLOCK.epochMs / 1000 - 4560 }],
      },
      shipped_14d: [{ date: FIXTURE_CLOCK.iso.slice(0, 10), dev: train + shipped, train }],
      usage: { providers: [{ provider: 'claude', used_percent: 41 }] },
      previews_count: 0,
    },
  };
}

async function cmdMaps() {
  const bundle = loadServerBundle();
  const fx = JSON.parse(readFileSync(join(FIXTURES_DIR, 'fixtures.json'), 'utf8'));
  const srv = await startProofServer(bundle, fixtureTab(fx, 17));
  const { chromium } = loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  const mapFaults = [];
  let mapsChecked = 0;

  try {
    const byScreen = new Map();
    for (const m of AGENT_MAP_CASES) {
      const k = m.screen.join('x');
      if (!byScreen.has(k)) byScreen.set(k, []);
      byScreen.get(k).push(m);
    }
    for (const [screenKey, entries] of byScreen) {
      const [W, H] = screenKey.split('x').map(Number);
      const touch = TOUCH_WIDTHS.has(W);
      for (const m of entries) {
        srv.state.tab = fixtureTab(fx, m.agents, true);
        const { ctx, page, diag } = await openServedPage(browser, srv.baseUrl, '/agents', { width: W, height: H, touch });
        try {
          const live = await page.evaluate(() => {
            const el = document.querySelector('.am3[data-am3]');
            const a = el && el._am;
            if (!a) return null;
            const r1 = v => Math.round(v * 10) / 10;
            const firstLogRow = document.querySelector('[data-am-log] .am-log-row, [data-am-log] .empty');
            const agents = [...a.M.byId.values()].filter(n => !n.job && !n.more && n.role !== 'director');
            const cards = new Map([...el.querySelectorAll('.am3-n')].map(node => [node.dataset.id, node]));
            return {
              agents: agents.length,
              // An agent shows as its own card, or in the nearest drawn card above it when that card is marked as folded.
              hidden: agents.filter(n => !cards.has(n.id) && cards.get(a.vis(n.id))?.dataset.fold !== 'closed').map(n => n.id),
              logPeek: el.dataset.logPeek || '',
              logRowBottom: firstLogRow ? r1(firstLogRow.getBoundingClientRect().bottom) : null,
              screenBudget: Number(el.dataset.screenH),
              mapHeight: Math.ceil(a.L.h * a.zoom),
            };
          });
          mapsChecked++;
          if (!live) {
            mapFaults.push(`${screenKey}·${m.agents}: missing .am3[data-am3]._am`);
          } else {
            // The fleet key names the agents without its Concierge.
            const expectedAgents = m.agents + Number(Boolean(fx.agents[m.agents].concierge));
            if (live.agents !== expectedAgents) mapFaults.push(`${screenKey}·${m.agents}: agent count ${live.agents} != ${expectedAgents}`);
            if (live.hidden.length) mapFaults.push(`${screenKey}·${m.agents}: agents not shown: ${live.hidden}`);
            if (live.logPeek === 'shown' && live.logRowBottom !== null && live.logRowBottom > H + 2) {
              mapFaults.push(`${screenKey}·${m.agents}: logPeek=shown but newest row bottom ${live.logRowBottom} > ${H}`);
            }
            if (!(live.mapHeight > 0 && live.mapHeight <= live.screenBudget + 1)) {
              mapFaults.push(`${screenKey}·${m.agents}: mapHeight ${live.mapHeight} > live screenBudget ${live.screenBudget}`);
            }
          }
          for (const d of diag.all()) mapFaults.push(`${screenKey}·${m.agents}: ${d}`);
        } finally {
          await ctx.close();
        }
      }
    }

    if (mapsChecked !== 45) mapFaults.push(`Expected 45 maps, checked ${mapsChecked}`);
    console.log(JSON.stringify({ subcommand: 'maps', mapsChecked, faults: mapFaults }));
    if (mapFaults.length) process.exitCode = 1;
  } finally {
    await browser.close();
    await srv.close();
  }
}

async function cmdAgentStates() {
  const bundle = loadServerBundle();
  const fx = JSON.parse(readFileSync(join(FIXTURES_DIR, 'fixtures.json'), 'utf8'));
  const index = JSON.parse(readFileSync(join(FIXTURES_DIR, 'index.json'), 'utf8'));
  const observedAt = FIXTURE_CLOCK.epochMs / 1000;
  const pool_routability = {
    observed_at: observedAt,
    pools: { 'agy-gemini': { state: 'routable', fresh_until: observedAt + 360 } },
  };
  const tab = { ...fixtureTab(fx, 17, true), pool_routability };
  const srv = await startProofServer(bundle, tab, modelsBoardFixture(fx));
  const { chromium } = loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  const faults = [];
  try {
    const scenarios = index.frames.filter(frame =>
      (['agents', 'agent'].includes(frame.page) && ASSERTED_SCREENS.includes(frame.screen.join('x')))
      || ['agent-silent', 'agents-routes'].includes(frame.state));
    assert.equal(scenarios.length, ASSERTED_SCREENS.length * 2 + 4);
    for (const frame of scenarios) {
      const [width, height] = frame.screen;
      const touch = TOUCH_WIDTHS.has(width);
      srv.state.tab = frame.state ? { ...fixtureTab(fx, '17r', true), pool_routability } : tab;
      const { ctx, page, diag } = await openServedPage(browser, srv.baseUrl, frame.url, { width, height, touch });
      try {
        const environment = await page.evaluate(() => ({
          coarse: matchMedia('(pointer: coarse)').matches,
          drawnBar: document.querySelector('.utb')?.getBoundingClientRect().height,
        }));
        assert.deepEqual(environment, { coarse: touch, drawnBar: frame.bar }, frame.file);
        for (const detail of diag.all()) faults.push(`${frame.file}: ${detail}`);
      } finally {
        await ctx.close();
      }
    }
  } finally {
    await browser.close();
    await srv.close();
  }
  console.log(JSON.stringify({ subcommand: 'states', faults }));
  if (faults.length) process.exitCode = 1;
}

async function cmdModels() {
  const bundle = loadServerBundle();
  const fx = JSON.parse(readFileSync(join(FIXTURES_DIR, 'fixtures.json'), 'utf8'));
  const index = JSON.parse(readFileSync(join(FIXTURES_DIR, 'index.json'), 'utf8'));
  const srv = await startProofServer(bundle, fixtureTab(fx, 17), modelsBoardFixture(fx));
  const { chromium } = loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable(), headless: true });
  const faults = [];
  const expect = (ok, message) => { if (!ok) faults.push(message); };
  const legend = page => page.evaluate(() => {
    const root = document.querySelector('.am3');
    const seats = [...root.querySelectorAll('.am3-n')];
    return {
      summary: document.querySelector('.am-legend > summary .sum-r')?.textContent,
      firstDt: document.querySelector('.am-legend-body > dt')?.textContent,
      buttons: [...document.querySelectorAll('[data-am-model]')].map(b => `${b.textContent.replace(/\s+/g, ' ').trim()}${b.getAttribute('aria-pressed') === 'true' ? '*' : ''}`),
      filter: root.dataset.modelFilter || null,
      focus: root.classList.contains('has-focus'),
      rel: seats.filter(n => n.classList.contains('is-rel')).map(n => n.dataset.model || 'folded'),
      others: seats.filter(n => !n.classList.contains('is-rel')).length,
      drawer: Boolean(document.querySelector('[data-am-drawer]')),
    };
  });
  try {
    for (const [width, height, touch] of [[1440, 900, false], [411, 793, true]]) {
      srv.state.tab = fixtureTab(fx, 17);
      const { ctx, page, diag } = await openServedPage(browser, srv.baseUrl, '/agents', { width, height, touch, clock: true });
      const label = `${width}x${height}`;
      try {
        const press = async model => {
          const btn = page.locator(`[data-am-model="${model}"]`);
          if (touch) await btn.tap(); else await btn.click();
        };
        const start = await legend(page);
        expect(start.summary === 'models · roles · repositories · states · signals', `${label}: summary ${start.summary}`);
        expect(start.firstDt === 'Models', `${label}: first legend row ${start.firstDt}`);
        expect(JSON.stringify(start.buttons) === JSON.stringify(['Codex 6', 'Neon 6', 'Opus 5', 'Sonnet 2', 'Fable 1']), `${label}: buttons ${start.buttons}`);
        expect(!start.filter && !start.focus, `${label}: a filter before any tap`);

        await press('opus-5-5');
        const opus = await legend(page);
        expect(opus.filter === 'opus-5-5' && opus.focus, `${label}: Opus tap did not filter`);
        expect(JSON.stringify(opus.buttons) === JSON.stringify(['Codex 6', 'Neon 6', 'Opus 5*', 'Sonnet 2', 'Fable 1']), `${label}: pressed ${opus.buttons}`);
        expect(opus.rel.length > 0 && opus.rel.every(m => m === 'opus-5-5' || m === 'folded'), `${label}: highlighted ${opus.rel}`);
        expect(opus.others > 0, `${label}: nothing dimmed`);

        await press('opus-5-5');
        const cleared = await legend(page);
        expect(!cleared.filter && !cleared.focus && !cleared.buttons.some(b => b.endsWith('*')), `${label}: second tap did not clear`);

        await press('gpt-6.2-sol');
        expect((await legend(page)).filter === 'gpt-6.2-sol', `${label}: Codex tap did not filter`);
        await page.keyboard.press('Escape');
        const escaped = await legend(page);
        expect(!escaped.filter && !escaped.buttons.some(b => b.endsWith('*')), `${label}: Escape did not clear`);

        // The next snapshot recounts the models; a filter on a model that left the map clears.
        await press('fable-5-2');
        srv.state.tab = fixtureTab(fx, 6);
        await page.clock.fastForward(30_000);
        await page.waitForFunction(() => document.querySelectorAll('[data-am-model]').length === 3, null, { timeout: 10000 });
        const six = await legend(page);
        expect(JSON.stringify(six.buttons) === JSON.stringify(['Opus 3', 'Codex 2', 'Neon 2']), `${label}: recount ${six.buttons}`);
        expect(!six.filter, `${label}: filter on a departed model stayed`);
        for (const detail of diag.all()) faults.push(`${label}: ${detail}`);
      } finally {
        await ctx.close();
      }
    }

    // Short model labels share the versioned chip, and a long Work action fits both drawer types.
    for (const [width, height, touch] of [[1440, 900, false], [411, 793, true]]) {
      const tab = fixtureTab(fx, 17, true);
      const director = tab.agents.find(row => row.role === 'director');
      const worker = tab.agents.find(row => row.node === 'wk-750b');
      const versionedOpus = tab.agents.find(row => row !== director && row.model === 'opus-5-5');
      const neon = tab.agents.filter(row => row.model === 'gemini-4-neon');
      const sol = tab.agents.filter(row => row.model === 'gpt-6.2-sol');
      director.model = 'opus';
      versionedOpus.st = versionedOpus.status = 'you';
      for (const [rows, label] of [[neon, 'neon'], [sol, 'sol']]) {
        rows[0].model = label;
        for (const row of rows.slice(0, 2)) row.st = row.status = 'you';
      }
      const concierge = tab.agents.find(row => row.role === 'concierge');
      expect(Boolean(concierge), `${width}: fixtureTab(17, true) missing concierge row`);
      if (concierge) {
        concierge.agent = concierge.prov = 'hermes';
        concierge.model = 'gpt-6.2-sol';
      }
      tab.agents.push({
        node: 'orca-folder-ps:unrecorded-test',
        role: 'helper',
        agent: 'codex',
        model: '',
        effort: '',
        st: 'you',
        status: 'you',
        connected: 'yes',
        title: 'Unrecorded model helper',
        unparented: true,
      });
      worker.issue_title = 'Long issue title with link text that wraps inside the drawer '.repeat(3);
      srv.state.tab = tab;
      const { ctx, page, diag } = await openServedPage(browser, srv.baseUrl, '/agents/wk-750b', { width, height, touch, clock: true });
      try {
        const drawer = page.locator('[data-am-drawer]');
        await drawer.waitFor();
        const fit = await drawer.evaluate(el => {
          const button = el.querySelector('a.btn.pri');
          if (!button) return null;
          const { left, right } = el.getBoundingClientRect();
          const action = button.getBoundingClientRect();
          return el.scrollWidth <= el.clientWidth + 1 && action.left >= left && action.right <= right + 1;
        });
        expect(fit, `${width}: long drawer action overflows`);
        if (touch) {
          const action = drawer.locator('a.btn.pri');
          const fullyInSheet = link => {
            const sheet = link.closest('.am-sheet').getBoundingClientRect();
            const button = link.getBoundingClientRect();
            return button.top >= sheet.top && button.bottom <= sheet.bottom + 1;
          };
          await action.scrollIntoViewIfNeeded();
          expect(await action.evaluate(fullyInSheet), `${width}: Work action cannot scroll fully into view`);
          await drawer.evaluate(el => { el.dataset.beforeAuditRefresh = '1'; });
          await page.clock.fastForward(30_000);
          await page.waitForFunction(() => document.querySelector('[data-am-drawer]:not([data-before-audit-refresh])'));
          expect(await action.evaluate(fullyInSheet), `${width}: refresh hid the scrolled Work action`);
        }
        const before = await legend(page);
        expect(before.buttons.filter(b => b === 'Opus 5').length === 1
          && !before.buttons.some(b => b.startsWith('opus ')), `${width}: duplicate bare Opus chip ${before.buttons}`);
        await page.locator('[data-am-model="opus-5-5"]').click();
        const after = await legend(page);
        expect(after.rel.includes('opus') && after.rel.includes('opus-5-5'), `${width}: Opus filter missed alias ${after.rel}`);
        for (const [key, short, label] of [['gemini-4-neon', 'neon', 'Neon'], ['gpt-6.2-sol', 'sol', 'Codex']]) {
          const expectedCount = key === 'gpt-6.2-sol' && concierge ? 7 : 6;
          expect(before.buttons.filter(b => b === `${label} ${expectedCount}`).length === 1
            && !before.buttons.some(b => b.startsWith(`${short} `)), `${width}: duplicate ${label} chip ${before.buttons}`);
          await page.locator(`[data-am-model="${key}"]`).click();
          const active = await legend(page);
          expect(active.rel.includes(short) && active.rel.includes(key), `${width}: ${label} filter missed alias ${active.rel}`);
        }
        // #996 items 1, 2, 3, 6: Codex icon survives hermes Concierge, no inline parent-unknown badge,
        // active detail button carries visible .ck checkmark across state changes, and missing-model rows count under "not recorded".
        const readDetailTicks = () => page.evaluate(() => [...document.querySelectorAll('[data-am-detail]')].map(btn => {
          const ck = btn.querySelector('.ck');
          return {
            key: btn.dataset.amDetail || '',
            checked: btn.getAttribute('aria-checked'),
            tick: ck?.textContent || '',
            vis: ck ? getComputedStyle(ck).visibility : '',
            w: ck ? Math.round(ck.getBoundingClientRect().width) : 0,
          };
        }));
        const frameChecks = await page.evaluate(() => {
          const codexBtn = document.querySelector('[data-am-model="gpt-6.2-sol"]');
          const unrecBtn = document.querySelector('[data-am-model="not-recorded"]');
          return {
            codexIdentity: codexBtn?.dataset.identity || '',
            codexHasPath: Boolean(codexBtn?.querySelector('svg.prov-ic path')),
            unrecText: unrecBtn?.textContent?.replace(/\s+/g, ' ').trim() || '',
            unrecHasUnknownMark: Boolean(unrecBtn?.querySelector('.sg.g-unknown')),
            parentUnknownBadges: document.querySelectorAll('.am3-n [data-parent-unknown]').length,
            orphanNodePresent: Boolean(document.querySelector('.am3-n[data-id="orca-folder-ps:unrecorded-test"]')),
          };
        });
        expect(frameChecks.codexIdentity === 'codex' && frameChecks.codexHasPath,
          `${width}: Codex legend icon missing with hermes Concierge: ${JSON.stringify(frameChecks)}`);
        expect(frameChecks.orphanNodePresent && frameChecks.parentUnknownBadges === 0,
          `${width}: orphan inline parent-unknown badge must not render: ${JSON.stringify(frameChecks)}`);
        const ticksAuto = await readDetailTicks();
        expect(ticksAuto.length === 3
          && ticksAuto.every(t => t.tick === '✓'
            && t.vis === (t.checked === 'true' ? 'visible' : 'hidden')
            && (t.checked !== 'true' || t.w > 0))
          && ticksAuto.find(t => t.key === 'auto')?.checked === 'true',
          `${width}: initial detail tick state invalid: ${JSON.stringify(ticksAuto)}`);
        await page.locator('[data-am-detail="0"]').click();
        const ticksLess = await readDetailTicks();
        expect(ticksLess.length === 3
          && ticksLess.every(t => t.tick === '✓'
            && t.vis === (t.checked === 'true' ? 'visible' : 'hidden')
            && (t.checked !== 'true' || t.w > 0))
          && ticksLess.find(t => t.key === '0')?.checked === 'true',
          `${width}: Less detail tick did not follow active state: ${JSON.stringify(ticksLess)}`);
        await page.locator('[data-am-detail="auto"]').click();
        expect(frameChecks.unrecText === 'not recorded 1' && frameChecks.unrecHasUnknownMark,
          `${width}: missing-model row not counted under not recorded: ${JSON.stringify(frameChecks)}`);
        await page.locator('[data-am-model="not-recorded"]').click();
        const unrecHighlighted = await page.evaluate(() =>
          document.querySelector('.am3-n[data-id="orca-folder-ps:unrecorded-test"]')?.classList.contains('is-rel') || false);
        expect(unrecHighlighted, `${width}: not-recorded legend filter did not highlight missing-model seat`);
        for (const detail of diag.all()) faults.push(`${width} audit: ${detail}`);
      } finally {
        await ctx.close();
      }
    }

    // On the Agent page a model tap closes the drawer's selection and highlights the model instead.
    const frame = index.frames.find(f => f.page === 'agent' && f.screen.join('x') === '1440x900');
    srv.state.tab = fixtureTab(fx, 17);
    const { ctx, page, diag } = await openServedPage(browser, srv.baseUrl, frame.url, { width: 1440, height: 900 });
    try {
      expect((await legend(page)).drawer, 'agent page opened without its drawer');
      await page.locator('[data-am-model="sonnet-5-5"]').click();
      const after = await legend(page);
      expect(after.filter === 'sonnet-5-5' && !after.drawer, `agent page: filter ${after.filter}, drawer ${after.drawer}`);
      expect(after.rel.length > 0 && after.rel.every(m => m === 'sonnet-5-5' || m === 'folded'), `agent page: highlighted ${after.rel}`);
      for (const detail of diag.all()) faults.push(`agent page: ${detail}`);
    } finally {
      await ctx.close();
    }
  } finally {
    await browser.close();
    await srv.close();
  }
  console.log(JSON.stringify({ subcommand: 'models', faults }));
  if (faults.length) process.exit(1);
}

function createSyncClient() {
  const rl = createInterface({ input: process.stdin });
  const queue = [];
  let waiter = null;
  rl.on('line', line => {
    if (waiter) {
      const w = waiter;
      waiter = null;
      w(line);
    } else {
      queue.push(line);
    }
  });
  return {
    async call(cmd, payload = {}) {
      process.stdout.write('SYNC:' + JSON.stringify({ cmd, ...payload }) + '\n');
      const line = queue.length ? queue.shift() : await new Promise(resolve => { waiter = resolve; });
      return JSON.parse(line);
    },
    close() {
      rl.close();
      process.stdin.pause();
    },
  };
}

async function startUnixBridgeServer({ socketPath, host, login, peer }) {
  let latestCookie = '';
  let hook = null;
  const stats = {
    previewsRequests: 0,
    htmlCsps: [],
    sseOpenCount: 0,
    sseTotalOpened: 0,
    sseClosedUrls: [],
    sseResponses: [],
  };
  const activeSse = new Map();

  const rewriteSetCookie = val => {
    const raw = String(val);
    const pair = raw.split(';')[0]?.trim() || '';
    if (pair.includes('=')) latestCookie = pair;
    // Map __Host-* cookie name over loopback HTTP only so Playwright's http://127.0.0.1 jar stores it;
    // every request translates it back to the exact __Host-* name before forwarding to App.connection.
    return raw.replace(/^__Host-/i, 'ce_loopback_').replace(/;\s*Secure\b/gi, '');
  };

  const restoreCookieHeader = raw => String(raw || '').replace(/(^|;\s*)ce_loopback_/g, '$1__Host-');

  const srv = createServer(async (req, res) => {
    const url = new URL(req.url, 'http://127.0.0.1');
    if (url.pathname === '/api/previews') stats.previewsRequests++;
    if (hook) {
      const action = await hook(url, req);
      if (action && typeof action === 'object' && 'status' in action) {
        res.writeHead(action.status, action.headers || { 'Content-Type': 'application/json' });
        res.end(action.body ?? JSON.stringify({ ok: false }));
        return;
      }
    }
    const headers = { ...req.headers };
    delete headers['accept-encoding'];
    delete headers.connection;
    headers.host = host;
    headers['tailscale-user-login'] = login;
    headers['x-forwarded-for'] = peer;
    if (headers.cookie) {
      headers.cookie = restoreCookieHeader(headers.cookie);
      latestCookie = headers.cookie;
    }
    if (headers.origin && headers.origin.startsWith('http://127.0.0.1:')) {
      headers.origin = `https://${host}`;
    }
    if (headers.referer && headers.referer.startsWith('http://127.0.0.1:')) {
      headers.referer = `https://${host}${new URL(headers.referer).pathname}${new URL(headers.referer).search}`;
    }

    const bodyChunks = [];
    for await (const chunk of req) bodyChunks.push(chunk);
    const body = Buffer.concat(bodyChunks);

    const upstream = httpRequest({
      socketPath,
      method: req.method,
      path: url.pathname + url.search,
      headers,
      agent: false,
    }, upRes => {
      const outHeaders = { ...upRes.headers };
      delete outHeaders['transfer-encoding'];
      if (outHeaders['set-cookie']) {
        outHeaders['set-cookie'] = Array.isArray(outHeaders['set-cookie'])
          ? outHeaders['set-cookie'].map(rewriteSetCookie)
          : rewriteSetCookie(outHeaders['set-cookie']);
      }
      if (String(outHeaders['content-type'] || '').includes('text/html')) {
        stats.htmlCsps.push({ path: url.pathname, status: upRes.statusCode, csp: outHeaders['content-security-policy'] || '' });
      }
      const chunks = [];
      upRes.on('data', c => chunks.push(c));
      upRes.on('end', () => {
        const respBuf = Buffer.concat(chunks);
        outHeaders['content-length'] = String(respBuf.length);
        res.writeHead(upRes.statusCode || 500, outHeaders);
        res.end(respBuf);
      });
    });
    upstream.on('error', err => {
      res.writeHead(502, { 'Content-Type': 'text/plain' });
      res.end(String(err?.message || err));
    });
    if (body.length) upstream.write(body);
    upstream.end();
  });

  await new Promise(resolve => srv.listen(0, '127.0.0.1', resolve));
  const { port } = srv.address();
  const baseUrl = `http://127.0.0.1:${port}`;
  assertLoopbackUrl(baseUrl);

  const openSse = (streamId, urlPath, lastEventId, { onOpen, onEvent, onError }) => {
    const req = httpRequest({
      socketPath,
      method: 'GET',
      path: urlPath,
      headers: {
        host,
        'tailscale-user-login': login,
        'x-forwarded-for': peer,
        ...(latestCookie ? { cookie: latestCookie } : {}),
        accept: 'text/event-stream',
        ...(lastEventId ? { 'last-event-id': lastEventId } : {}),
      },
      agent: false,
    }, res => {
      stats.sseResponses.push({
        url: urlPath,
        status: res.statusCode,
        contentType: res.headers['content-type'] || '',
        csp: res.headers['content-security-policy'] || '',
      });
      if (res.statusCode !== 200) {
        activeSse.delete(streamId);
        res.resume();
        onError(true);
        return;
      }
      stats.sseOpenCount++;
      stats.sseTotalOpened++;
      activeSse.set(streamId, { req, res, url: urlPath, counted: true });
      onOpen();
      let buf = '';
      res.setEncoding('utf8');
      res.on('data', chunk => {
        buf += chunk.replace(/\r\n/g, '\n');
        let idx;
        while ((idx = buf.indexOf('\n\n')) !== -1) {
          const block = buf.slice(0, idx);
          buf = buf.slice(idx + 2);
          if (!block.trim()) continue;
          let evType = 'message';
          let evId = '';
          const dataLines = [];
          for (const line of block.split('\n')) {
            if (!line || line.startsWith(':')) continue;
            if (line.startsWith('event:')) evType = line.slice(6).trim();
            else if (line.startsWith('id:')) evId = line.slice(3).trim();
            else if (line.startsWith('data:')) dataLines.push(line.slice(5).trimStart());
          }
          if (dataLines.length) onEvent(evType, dataLines.join('\n'), evId);
        }
      });
      res.on('end', () => {
        const entry = activeSse.get(streamId);
        if (entry) {
          activeSse.delete(streamId);
          if (entry.counted) stats.sseOpenCount = Math.max(0, stats.sseOpenCount - 1);
          onError(false);
        }
      });
    });
    activeSse.set(streamId, { req, res: null, url: urlPath, counted: false });
    req.on('error', () => {
      const entry = activeSse.get(streamId);
      if (entry) {
        activeSse.delete(streamId);
        if (entry.counted) stats.sseOpenCount = Math.max(0, stats.sseOpenCount - 1);
        onError(false);
      }
    });
    req.end();
  };

  const closeSse = streamId => {
    const entry = activeSse.get(streamId);
    if (!entry) return;
    activeSse.delete(streamId);
    if (entry.counted) stats.sseOpenCount = Math.max(0, stats.sseOpenCount - 1);
    stats.sseClosedUrls.push(entry.url);
    try { entry.res?.destroy(); } catch {}
    try { entry.req?.destroy(); } catch {}
  };

  const closeAllSse = () => {
    for (const id of [...activeSse.keys()]) closeSse(id);
  };

  return {
    baseUrl,
    stats,
    setHook(fn) { hook = fn; },
    openSse,
    closeSse,
    closeAllSse,
    async close() {
      closeAllSse();
      await new Promise(resolve => srv.close(resolve));
    },
  };
}

async function openRealServerPage(browser, bridge, path, {
  width = 1440, height = 900, touch = false, reducedMotion = 'no-preference', clock = false, waitForCard = true,
  waitForData = true, sseGate = null,
} = {}) {
  const violations = [];
  const ctx = await createGuardedContext(browser, bridge.baseUrl, {
    viewport: { width, height },
    hasTouch: touch,
    isMobile: touch,
    deviceScaleFactor: 1,
    reducedMotion,
  }, { onViolation: v => violations.push(v) });
  const page = await ctx.newPage();

  await page.exposeFunction('__ceOpenRealSse', async (id, url, lastEventId) => {
    if (sseGate) await sseGate();
    bridge.openSse(id, url, lastEventId, {
      onOpen: () => page.evaluate(sid => window.__ceSseOnOpen?.(sid), id).catch(() => {}),
      onEvent: (type, data, lastEventId) => page.evaluate(
        ({ sid, type, data, lastEventId }) => window.__ceSseOnEvent?.(sid, type, data, lastEventId),
        { sid: id, type, data, lastEventId },
      ).catch(() => {}),
      onError: terminal => page.evaluate(
        ({ sid, terminal }) => window.__ceSseOnError?.(sid, terminal), { sid: id, terminal },
      ).catch(() => {}),
    });
  });
  await page.exposeFunction('__ceCloseRealSse', id => {
    bridge.closeSse(id);
  });

  // Relay genuine SSE frames from the real Python App.api_om_comms_stream into guarded offline Chromium.
  await page.addInitScript(() => {
    let nextSseId = 1;
    const streams = new Map();
    window.__ceSseStreams = [];
    window.__ceSseMessageCount = 0;
    window.__ceSseOnOpen = id => {
      const s = streams.get(id);
      if (!s || s.readyState !== EventSource.CONNECTING) return;
      s.readyState = EventSource.OPEN;
      s.onopen?.(new Event('open'));
    };
    window.__ceSseOnEvent = (id, type, data, lastEventId) => {
      const s = streams.get(id);
      if (!s || s.readyState !== EventSource.OPEN) return;
      const ev = new MessageEvent(type, { data, lastEventId });
      if (lastEventId) s.lastEventId = lastEventId;
      if (type === 'message') {
        window.__ceSseMessageCount += 1;
        s.onmessage?.(ev);
      } else {
        s.dispatchEvent(ev);
      }
    };
    window.__ceSseOnError = (id, terminal) => {
      const s = streams.get(id);
      if (!s || s.readyState === EventSource.CLOSED) return;
      s.readyState = terminal ? EventSource.CLOSED : EventSource.CONNECTING;
      if (terminal) streams.delete(id);
      else s.retry = setTimeout(() => window.__ceOpenRealSse(id, s.url, s.lastEventId), 3000);
      s.onerror?.(new Event('error'));
    };
    window.EventSource = class extends EventTarget {
      static CONNECTING = 0;
      static OPEN = 1;
      static CLOSED = 2;

      constructor(url) {
        super();
        this._id = `${Date.now()}-${nextSseId++}-${Math.random().toString(36).slice(2, 8)}`;
        this.url = url;
        this.readyState = EventSource.CONNECTING;
        streams.set(this._id, this);
        window.__ceSseStreams.push(this);
        window.__ceOpenRealSse(this._id, url, '');
      }

      close() {
        if (this.readyState === EventSource.CLOSED) return;
        this.readyState = EventSource.CLOSED;
        clearTimeout(this.retry);
        streams.delete(this._id);
        window.__ceCloseRealSse(this._id);
      }
    };
  });

  if (clock) await page.clock.install({ time: FIXTURE_CLOCK.epochMs });
  else await page.addInitScript(frozenClockScript());
  const diag = attachPageDiagnostics(page, { originViolations: violations });
  await page.goto(bridge.baseUrl + path, { waitUntil: waitForData ? 'domcontentloaded' : 'commit' });
  if (waitForData) await waitForPageReady(page);
  if (waitForCard) {
    try {
      await page.locator('.am3 .am3-n').first().waitFor({ timeout: 10000 });
    } catch (err) {
      const snap = await page.evaluate(() => ({
        url: window.location.href,
        text: document.body?.innerText?.slice(0, 400) || '',
        ready: document.documentElement.dataset.ready,
      })).catch(() => ({}));
      throw new Error(`Timed out waiting for .am3 .am3-n on ${path}: diag=${JSON.stringify(diag.all())} snap=${JSON.stringify(snap)}`, { cause: err });
    }
  }
  return { ctx, page, diag };
}

async function cmdRealLive() {
  const cfg = JSON.parse(process.argv[3]);
  const sync = createSyncClient();
  const bridge = await startUnixBridgeServer(cfg);
  const { chromium } = loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable(), headless: true });
  const faults = [];
  const {
    encodedLead, routedWorker, silentFallbackWorker, probeWorker, longA, longB, longHan, hiddenWorker,
  } = cfg;

  const dropExpectedDiag = (diag, status, urlPart) => {
    for (let i = diag.failedAssets.length - 1; i >= 0; i--) {
      if (diag.failedAssets[i].includes(`HTTP ${status}`) && diag.failedAssets[i].includes(urlPart)) {
        diag.failedAssets.splice(i, 1);
      }
    }
    const statusText = status === 503 ? '503 (Service Unavailable)' : '403 (Forbidden)';
    for (let i = diag.consoleErrors.length - 1; i >= 0; i--) {
      if (diag.consoleErrors[i].includes(statusText)) diag.consoleErrors.splice(i, 1);
    }
  };

  try {
    // 1. Real App.route encoded cold load, production CSP, real _page_agents() silent+fallback marks,
    //    Back/Forward drawer-before-relayout, unchanged poll focus, controlled 503, #804 skips, 194-char IDs,
    //    real cross-document /releases navigation & Back with held /api/om?view=agents read, empty board,
    //    and explicit document Reload after refusal.
    const { ctx, page, diag } = await openRealServerPage(browser, bridge, encodedLead, {
      width: 1440, height: 900, clock: true,
    });
    try {
      await page.locator('[data-am-drawer]').waitFor({ timeout: 5000 });
      await page.waitForFunction(() => window.__ceSseStreams.some(s => s.readyState === EventSource.OPEN), null, { timeout: 5000 });

      const cspEntry = bridge.stats.htmlCsps.find(h => h.path === encodedLead);
      if (!cspEntry || cspEntry.status !== 200 || !cspEntry.csp.includes("style-src 'self'")) {
        faults.push(`real App.route CSP missing on encoded cold load: ${JSON.stringify(cspEntry)}`);
      }
      const sseResp = bridge.stats.sseResponses[0];
      if (!sseResp || sseResp.status !== 200 || !sseResp.contentType.includes('text/event-stream')) {
        faults.push(`real App.api_om_comms_stream handshake failed: ${JSON.stringify(sseResp)}`);
      }

      const initCheck = await page.evaluate(({ sfbId, rwId }) => ({
        drawerHeading: document.querySelector('[data-am-drawer] h3')?.textContent?.trim() || '',
        absentMark: Boolean(document.querySelector('.am3-n[data-id="role:os/lead"] [data-health="absent"]')),
        labCard: document.querySelector('.am3-n[data-id="orca-folder:lab:t1:l1"]')?.textContent || '',
        xssCard: document.querySelector(`.am3-n[data-id="${rwId}"]`)?.textContent || '',
        sfbWorking: document.querySelector(`.am3-n[data-id="${sfbId}"]`)?.classList.contains('s-working') || false,
        sfbSilentMark: document.querySelector(`.am3-n[data-id="${sfbId}"] [data-route-mark="silent"]`)?.textContent?.trim() || '',
        sfbFallbackMark: document.querySelector(`.am3-n[data-id="${sfbId}"] [data-route-mark="fallback"]`)?.textContent?.trim() || '',
        summarySilent: document.querySelector('[data-am-sum] [data-am-silent]')?.textContent?.trim() || '',
      }), { sfbId: silentFallbackWorker, rwId: routedWorker });

      if (!initCheck.drawerHeading.includes('os')) faults.push(`a9.6 cold encoded drawer failed: ${JSON.stringify(initCheck)}`);
      if (!initCheck.absentMark) faults.push('PoD#4b C30 absent mark missing');
      if (!initCheck.labCard.includes('Verified Lab Topic Title')) faults.push(`a11.6 Lab topic_title missing: ${initCheck.labCard}`);
      if (!initCheck.xssCard.includes('<script>&"safe"</script>')) faults.push(`XSS text not escaped once: ${initCheck.xssCard}`);
      if (!initCheck.sfbWorking || !initCheck.sfbSilentMark.includes('11m') || !initCheck.sfbFallbackMark || !initCheck.summarySilent.includes('1 silent')) {
        faults.push(`a3.6 real _page_agents() silent/fallback marks missing on card: ${JSON.stringify(initCheck)}`);
      }

      faults.push(...await checkServedFaceI8I11(ctx, page, encodedLead, {
        width: 1440, height: 900, touch: false, requireMarks: true,
      }));

      // Click silent+fallback worker and assert both marks on drawer as well (a3.6).
      await page.locator(`.am3-n[data-id="${silentFallbackWorker}"]`).click();
      await page.locator(`[data-am-drawer][data-agent-id="${silentFallbackWorker}"]`).waitFor({ timeout: 5000 });
      const sfbDrawer = await page.evaluate(() => ({
        silent: document.querySelector('[data-am-drawer] [data-route-mark="silent"]')?.textContent?.trim() || '',
        fallback: document.querySelector('[data-am-drawer] [data-route-mark="fallback"]')?.textContent?.trim() || '',
        asked: document.querySelector('[data-am-drawer] [data-route-asked]')?.textContent?.trim() || '',
        reason: document.querySelector('[data-am-drawer] [data-route-reason]')?.textContent?.trim() || '',
      }));
      if (!sfbDrawer.silent.includes('11m') || !sfbDrawer.fallback || !sfbDrawer.asked.includes('gpt-6.2-sol') || !sfbDrawer.reason.includes('sol pool paused')) {
        faults.push(`a3.6 real _page_agents() silent/fallback marks missing on drawer: ${JSON.stringify(sfbDrawer)}`);
      }

      // Flush the click's own scheduled drawer relayout frame, then instrument layout count,
      // focus drawer close button, and run two unchanged 30s polls (R4, a11.5).
      await page.clock.runFor(50);
      await page.evaluate(() => {
        const m = document.querySelector('.am3')._am;
        window.__layoutCalls = 0;
        const orig = m.layout.bind(m);
        m.layout = (...a) => { window.__layoutCalls++; return orig(...a); };
        document.querySelector('[data-am-close]').focus();
      });
      for (let i = 0; i < 2; i++) {
        const resp = page.waitForResponse(r => new URL(r.url()).searchParams.get('view') === 'agents');
        await page.clock.fastForward(30_000);
        await resp;
      }
      const afterPolls = await page.evaluate(() => ({
        layoutCalls: window.__layoutCalls,
        activeFocusId: document.activeElement?.getAttribute('data-focus-id') || '',
      }));
      if (afterPolls.layoutCalls !== 0) faults.push(`R4 unchanged poll called layout() ${afterPolls.layoutCalls} times`);
      if (!afterPolls.activeFocusId.endsWith(':close')) faults.push(`a11.5 drawer lost focus across polls: ${afterPolls.activeFocusId}`);

      // a3.4: Browser Back/Forward applies side-drawer geometry BEFORE relayout.
      await page.locator('[data-am-close]').click();
      await page.waitForFunction(() => window.location.pathname === '/agents' && !document.querySelector('[data-am-drawer]'));
      const geoOverview = await page.evaluate(() => ({
        stageW: document.querySelector('.am3-stage').clientWidth,
        canvasW: parseFloat(document.querySelector('.am3-canvas').style.width),
        overflow: document.documentElement.scrollWidth - window.innerWidth,
      }));
      await page.locator(`.am3-n[data-id="${routedWorker}"]`).click();
      await page.locator(`[data-am-drawer][data-agent-id="${routedWorker}"]`).waitFor();
      await page.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))));
      const geoDetail = await page.evaluate(() => ({
        stageW: document.querySelector('.am3-stage').clientWidth,
        canvasW: parseFloat(document.querySelector('.am3-canvas').style.width),
        overflow: document.documentElement.scrollWidth - window.innerWidth,
      }));
      if (!(geoOverview.stageW > geoDetail.stageW + 100)) {
        faults.push(`a3.4 expected side drawer to narrow stage: overview=${JSON.stringify(geoOverview)} detail=${JSON.stringify(geoDetail)}`);
      }
      // Real history Back: drawer removed BEFORE relayout -> canvas immediately expands to wide overview width.
      await page.goBack();
      await page.waitForFunction(() => window.location.pathname === '/agents' && !document.querySelector('[data-am-drawer]'));
      const geoAfterBack = await page.evaluate(() => ({
        stageW: document.querySelector('.am3-stage').clientWidth,
        canvasW: parseFloat(document.querySelector('.am3-canvas').style.width),
        overflow: document.documentElement.scrollWidth - window.innerWidth,
      }));
      if (Math.abs(geoAfterBack.canvasW - geoOverview.stageW) > 2 || geoAfterBack.overflow > 1) {
        faults.push(`a3.4 Back relayout used stale drawer width: afterBack=${JSON.stringify(geoAfterBack)} overview=${JSON.stringify(geoOverview)}`);
      }
      // Real history Forward: drawer installed BEFORE relayout -> canvas immediately fits narrowed stage with zero overflow.
      await page.goForward();
      await page.locator(`[data-am-drawer][data-agent-id="${routedWorker}"]`).waitFor();
      const geoAfterFwd = await page.evaluate(() => ({
        stageW: document.querySelector('.am3-stage').clientWidth,
        canvasW: parseFloat(document.querySelector('.am3-canvas').style.width),
        overflow: document.documentElement.scrollWidth - window.innerWidth,
      }));
      if (Math.abs(geoAfterFwd.canvasW - geoDetail.stageW) > 2 || geoAfterFwd.overflow > 1) {
        faults.push(`a3.4 Forward relayout used stale overview width: afterFwd=${JSON.stringify(geoAfterFwd)} detail=${JSON.stringify(geoDetail)}`);
      }

      // #804 route skips + 194-char IDs.
      const skipped = page.locator('[data-am-drawer] [data-route-skips]');
      await skipped.waitFor();
      const skipLines = await skipped.locator('div').allTextContents();
      const expectedWords = [
        'Route paused', 'Route soft-drained', 'Same model family as the author',
        'Earlier provider refusal', 'excluded <for this dispatch> & verified',
      ];
      if (JSON.stringify(skipLines) !== JSON.stringify(expectedWords.map(w => `codex/gpt-6.2-sol/high · ${w}`))) {
        faults.push(`#804 route skip reasons: ${JSON.stringify(skipLines)}`);
      }
      await page.locator(`.am3-n[data-id="${longA}"]`).click();
      await page.waitForFunction(u => window.location.pathname === u, '/agents/' + encodeURIComponent(longA));
      if ((await skipped.textContent()).trim() !== 'None') faults.push('#804 empty route skips should read None');
      await page.locator(`.am3-n[data-id="${longB}"]`).click();
      await page.waitForFunction(u => window.location.pathname === u, '/agents/' + encodeURIComponent(longB));
      if ((await skipped.textContent()).trim() !== 'Not recorded') faults.push('#804 missing route skips should read Not recorded');

      // The previous board display remains actionable through an ordinary transient refresh failure.
      bridge.setHook(url => (url.pathname === '/api/om' && url.searchParams.get('view') === 'agents' ? { status: 503 } : null));
      const failResp = page.waitForResponse(r => new URL(r.url()).searchParams.get('view') === 'agents' && r.status() === 503);
      await page.clock.fastForward(30_000);
      await failResp;
      await page.waitForFunction(() => /stale/.test(document.querySelector('.utb-status')?.textContent || ''));
      bridge.setHook(null);
      await sync.call('publish_roster_review');
      const countBeforeFlight = await page.evaluate(() => window.__ceSseMessageCount || 0);
      await sync.call('publish_comms_probe_late', { label: 'PROBE_IN_FLIGHT' });
      await page.waitForFunction(c => (window.__ceSseMessageCount || 0) > c, countBeforeFlight, { timeout: 5000 });
      const packet = page.locator('.am3-sig .head').first();
      await packet.waitFor({ timeout: 5000 });
      await packet.evaluate(head => {
        window.__heldProbeAnimation = head.getAnimations()[0];
        window.__heldProbeAnimation.pause();
      });
      if (!await page.locator(`.am3-n[data-id="${routedWorker}"].s-working`).count()
          || !/stale/.test(await page.locator('.utb-status').textContent())) {
        faults.push('Roster changed the board state or cleared a failed refresh');
      }
      dropExpectedDiag(diag, 503, '/api/om?view=agents');

      // The real writer publishes gone in the board observation's whole second.
      await sync.call('publish_roster_probe_gone');
      await page.waitForFunction(() => window.__heldProbeAnimation.playState === 'idle', null, { timeout: 5000 });
      await sync.call('publish_roster_probe_working');
      const countBeforeLate = await page.evaluate(() => window.__ceSseMessageCount || 0);
      await sync.call('publish_comms_probe_late');
      await page.waitForFunction(c => (window.__ceSseMessageCount || 0) > c, countBeforeLate, { timeout: 5000 });
      if (await page.getByText('LATE_PROBE_DISPATCH', { exact: true }).count()) {
        faults.push('Fenced departed worker leaked LATE_PROBE_DISPATCH into Session Log');
      }
      if (!await page.locator(`.am3-n[data-id="${probeWorker}"].s-working`).count()
          || await page.locator(`.am3-pill[data-to="${probeWorker}"], .am3-sig .head`).count()) {
        faults.push('Same-second gone changed board presentation or let a late signal land');
      }

      // A board replacement, including a worker settling, updates the card, summary and drawer together.
      await page.locator(`.am3-n[data-id="${silentFallbackWorker}"]`).click();
      const freshSnapshot = async () => {
        const fresh = page.waitForResponse(r => new URL(r.url()).searchParams.get('view') === 'agents' && r.ok());
        await page.clock.fastForward(30_000);
        await fresh;
      };
      await sync.call('set_mode', { mode: 'settled' });
      await freshSnapshot();
      await page.locator(`.am3-n[data-id="${silentFallbackWorker}"].s-idle`).waitFor({ state: 'attached' });
      if (await page.locator('[data-am-silent], [data-am-drawer] [data-route-mark="silent"]').count()
          || (await page.locator('[data-am-drawer]').textContent()).includes('Orca says working')) {
        faults.push('Settled board worker retained a silent count or an output-age claim');
      }
      await sync.call('set_mode', { mode: 'normal' });
      await freshSnapshot();
      await page.locator('[data-am-drawer] [data-route-mark="silent"]').waitFor();
      const countBeforeRefreshProbe = await page.evaluate(() => window.__ceSseMessageCount || 0);
      await sync.call('publish_comms_probe_late', { label: 'PROBE_AFTER_BOARD_REFRESH' });
      await page.waitForFunction(c => (window.__ceSseMessageCount || 0) > c, countBeforeRefreshProbe, { timeout: 5000 });
      if (await page.locator(`.am3-pill[data-to="${probeWorker}"], .am3-sig .head`).count()) {
        faults.push('Board refresh or a later roster state revived a fenced receiver');
      }

      // Cross-document navigation to real Releases and Back with a held Agents read.
      const mpaPageErrors = [];
      page.on('pageerror', e => {
        const isBlinkMpaAbort = e?.name === 'InvalidStateError' && !e?.stack
          && e?.message === 'Transition was aborted because of invalid state. ViewTransition opt-in disabled';
        if (!isBlinkMpaAbort) mpaPageErrors.push(`${e?.name || 'Error'}: ${e?.message || e}`);
      });

      const closedBefore = bridge.stats.sseClosedUrls.length;
      await Promise.all([
        page.waitForURL(bridge.baseUrl + '/releases'),
        page.locator('.sub-tabs .sub-tab', { hasText: 'Releases' }).click(),
      ]);
      await page.locator('[data-ce-mount="releases-page"]').waitFor({ timeout: 10000 });
      await waitForPageReady(page);
      if (bridge.stats.sseOpenCount !== 0 || bridge.stats.sseClosedUrls.length <= closedBefore) {
        faults.push(`real /releases navigation did not close upstream SSE: open=${bridge.stats.sseOpenCount}`);
      }

      // Hold /api/om?view=agents while going Back to /agents: ZERO SSE streams may open until admitted read resolves.
      let releaseHeldAgents = null;
      let agentsHoldHit = null;
      const agentsHeldReady = new Promise(resolve => { agentsHoldHit = resolve; });
      const openedBeforeBack = bridge.stats.sseTotalOpened;
      bridge.setHook(async url => {
        if (url.pathname === '/api/om' && url.searchParams.get('view') === 'agents') {
          agentsHoldHit?.();
          await new Promise(resolve => { releaseHeldAgents = resolve; });
        }
        return null;
      });
      const backNav = page.goBack({ waitUntil: 'domcontentloaded' });
      await agentsHeldReady;
      await new Promise(r => setTimeout(r, 150));
      if (bridge.stats.sseOpenCount !== 0 || bridge.stats.sseTotalOpened !== openedBeforeBack) {
        faults.push(`a3.4 cross-document Back opened SSE before held /api/om?view=agents resolved: open=${bridge.stats.sseOpenCount}`);
      }
      bridge.setHook(null);
      releaseHeldAgents?.();
      await backNav;
      await waitForPageReady(page);
      await page.locator('.am3 .am3-n').first().waitFor({ timeout: 10000 });
      await page.waitForFunction(() => window.__ceSseStreams.some(s => s.readyState === EventSource.OPEN), null, { timeout: 5000 });
      if (bridge.stats.sseOpenCount !== 1 || bridge.stats.sseTotalOpened !== openedBeforeBack + 1) {
        faults.push(`a3.4 cross-document Back did not open exactly one fresh SSE stream: open=${bridge.stats.sseOpenCount}`);
      }
      await page.locator(`[data-am-drawer][data-agent-id="${silentFallbackWorker}"]`).waitFor();
      await sync.call('publish_roster_probe_gone');
      const countBeforePersisted = await page.evaluate(() => window.__ceSseMessageCount || 0);
      await sync.call('publish_comms_probe_late', { label: 'PROBE_BEFORE_PERSISTED_BACK' });
      await page.waitForFunction(c => (window.__ceSseMessageCount || 0) > c, countBeforePersisted, { timeout: 5000 });
      if (await page.locator(`.am3-pill[data-to="${probeWorker}"], .am3-sig .head`).count()) {
        faults.push('Persisted Back setup failed to fence the departed receiver');
      }
      await sync.call('reset_roster_live');

      // Persisted restoration must fence both the held response and an expired production publication.
      let releasePersisted = null;
      let persistedHit = null;
      const persistedReady = new Promise(resolve => { persistedHit = resolve; });
      const openedBeforePersisted = bridge.stats.sseTotalOpened;
      bridge.setHook(async url => {
        if (url.pathname === '/api/om' && url.searchParams.get('view') === 'agents') {
          persistedHit?.();
          await new Promise(resolve => { releasePersisted = resolve; });
        }
        return null;
      });
      await sync.call('expire_board');
      await page.evaluate(() => {
        const old = window.__ceSseStreams.at(-1);
        window.dispatchEvent(new PageTransitionEvent('pagehide', { persisted: true }));
        window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }));
        old.onmessage(new MessageEvent('message', {
          data: JSON.stringify({ id: 'stale-sse', to: 'director', msg: 'STALE_STREAM_DELIVERY' }),
        }));
      });
      const checkRestoreFence = async phase => {
        if (bridge.stats.sseOpenCount !== 0 || bridge.stats.sseTotalOpened !== openedBeforePersisted
            || await page.locator('.am3-n, [data-am-close], [data-am-drawer] a[href]').count()
            || await page.getByText('STALE_STREAM_DELIVERY', { exact: true }).count()) {
          faults.push(`Persisted Back left stale actions or SSE active during ${phase}`);
        }
      };
      await persistedReady;
      await checkRestoreFence('the held reply');
      const staleResp = page.waitForResponse(r => new URL(r.url()).searchParams.get('view') === 'agents' && r.ok());
      bridge.setHook(null);
      releasePersisted?.();
      if (!(await (await staleResp).json()).tab?.build?.stale) {
        faults.push('Persisted Back did not receive production build.stale');
      }
      await page.locator('[data-am-error]').waitFor({ timeout: 5000 });
      await checkRestoreFence('the expired 200 response');

      await sync.call('restore_board');
      await freshSnapshot();
      await page.locator(`[data-am-drawer][data-agent-id="${silentFallbackWorker}"]`).waitFor();
      await page.waitForFunction(() => window.__ceSseStreams.at(-1)?.readyState === EventSource.OPEN, null, { timeout: 5000 });
      if (bridge.stats.sseTotalOpened !== openedBeforePersisted + 1) {
        faults.push('Persisted Back did not open one new stream after receiving a current snapshot');
      }
      const countAfterPersisted = await page.evaluate(() => window.__ceSseMessageCount || 0);
      await sync.call('publish_comms_probe_late', { label: 'PROBE_AFTER_PERSISTED_BACK' });
      await page.waitForFunction(c => (window.__ceSseMessageCount || 0) > c, countAfterPersisted, { timeout: 5000 });
      await page.locator(`.am3-pill[data-to="${probeWorker}"]`).waitFor({ timeout: 5000 });

      // The Agents map and answers can return before the restored visit's independent board read.
      const inboxToggle = page.locator('.utb-inbox[data-inbox-toggle]');
      const priorAction = page.locator('[data-inbox] a[href="/steps/held-board-probe"]');
      const currentAction = page.locator('[data-inbox] a[href="/steps/current-board-probe"]');
      await sync.call('set_inbox_step', { step: 'held-board-probe' });
      await freshSnapshot();
      await page.locator('.utb-inbox[data-inbox-count="1"]').waitFor();
      await inboxToggle.click();
      await priorAction.waitFor();

      await sync.call('set_inbox_step', { step: 'current-board-probe' });
      let boardHit;
      let releaseRestoredBoard;
      const restoredBoardHeld = new Promise(resolve => { boardHit = resolve; });
      const restoredBoardGate = new Promise(resolve => { releaseRestoredBoard = resolve; });
      const isWorkRead = (response, view) => response.ok()
        && new URL(response.url()).searchParams.get('view') === view;
      bridge.setHook(async url => {
        if (url.pathname === '/api/om' && url.searchParams.get('view') === 'board') {
          boardHit();
          await restoredBoardGate;
        }
        return null;
      });
      const restoredAgents = page.waitForResponse(r => isWorkRead(r, 'agents'));
      const restoredAnswers = page.waitForResponse(r => isWorkRead(r, 'answers'));
      const restoredBoard = page.waitForResponse(r => isWorkRead(r, 'board'));
      try {
        await page.evaluate(() => {
          window.dispatchEvent(new PageTransitionEvent('pagehide', { persisted: true }));
          window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }));
        });
        await restoredBoardHeld;
        await (await restoredAgents).finished();
        await (await restoredAnswers).finished();
        await page.locator(`[data-am-drawer][data-agent-id="${silentFallbackWorker}"]`).waitFor();
        await page.clock.runFor(50);
        if (await page.locator('[data-inbox]').count()) faults.push('Restored Agents left the old inbox open');
        await inboxToggle.click();
        if (await priorAction.count() || await currentAction.count() || await inboxToggle.getAttribute('data-inbox-count') !== '0'
            || await page.locator('.utb-ctl-main').getAttribute('aria-label') !== 'Agents · not read') {
          faults.push('Restored Agents exposed an inbox action before the current board reply');
        }
      } finally {
        bridge.setHook(null);
        releaseRestoredBoard();
      }
      await restoredBoard;
      await currentAction.waitFor();
      const inboxCount = await inboxToggle.getAttribute('data-inbox-count');
      const workingControl = await page.locator('.utb-ctl-main').getAttribute('aria-label');
      const snapshotStatus = await page.locator('.utb-status').textContent();
      if (await priorAction.count() || inboxCount !== '1' || workingControl !== 'Agents · 9 working'
          || !snapshotStatus.includes('snapshot 16:18')) {
        faults.push(`Current board reply did not restore inbox or top bar (${inboxCount}, ${workingControl}, ${snapshotStatus})`);
      }
      await sync.call('set_inbox_step', { step: '' });

      // a3.7: Empty board response `agents: []` renders clean empty state with zero clickable Director cards.
      await sync.call('set_mode', { mode: 'empty' });
      const emptyResp = page.waitForResponse(r => new URL(r.url()).searchParams.get('view') === 'agents' && r.ok());
      await page.clock.fastForward(30_000);
      await emptyResp;
      await page.locator('[data-am-empty="1"]').waitFor({ timeout: 5000 });
      const emptyCheck = await page.evaluate(() => ({
        cards: document.querySelectorAll('.am3-n').length,
        dirLinks: document.querySelectorAll('a[href*="/agents/director"]').length,
      }));
      if (emptyCheck.cards !== 0 || emptyCheck.dirLinks !== 0) {
        faults.push(`a3.7 empty agents:[] drew actionable Director: ${JSON.stringify(emptyCheck)}`);
      }
      await sync.call('set_mode', { mode: 'normal' });
      const restoreResp = page.waitForResponse(r => new URL(r.url()).searchParams.get('view') === 'agents' && r.ok());
      await page.clock.fastForward(30_000);
      await restoreResp;
      await page.locator('.am3 .am3-n').first().waitFor({ timeout: 5000 });

      // An Agents refusal must fence a shared board reply already in flight, with no automatic retry.
      await page.locator(`.am3-n[data-id="${routedWorker}"]`).click();
      const encodedWorker = '/agents/' + encodeURIComponent(routedWorker);
      let releaseBoard;
      let boardRequested;
      const boardHeld = new Promise(resolve => { boardRequested = resolve; });
      const boardGate = new Promise(resolve => { releaseBoard = resolve; });
      bridge.setHook(async url => {
        if (url.pathname !== '/api/om') return null;
        if (url.searchParams.get('view') === 'board') {
          boardRequested();
          await boardGate;
        }
        if (url.searchParams.get('view') === 'agents') return { status: 403 };
        return null;
      });
      const deniedResp = page.waitForResponse(r => new URL(r.url()).searchParams.get('view') === 'agents' && r.status() === 403);
      await page.clock.fastForward(30_000);
      await boardHeld;
      await deniedResp;
      const reload = page.getByRole('link', { name: 'Reload', exact: true });
      await reload.waitFor({ timeout: 5000 });
      if (await reload.getAttribute('href') !== encodedWorker || await page.locator('[data-am-split]').count()
          || bridge.stats.sseOpenCount !== 0) {
        faults.push('Refusal left stale actions or SSE, or lost the encoded Reload destination');
      }
      dropExpectedDiag(diag, 403, '/api/om?view=agents');
      bridge.setHook(null);
      releaseBoard();
      const readsAfterRefusal = [];
      const readProbe = request => {
        if (new URL(request.url()).pathname === '/api/om') readsAfterRefusal.push(request.url());
      };
      page.on('request', readProbe);
      await page.clock.fastForward(60_000);
      page.off('request', readProbe);
      if (readsAfterRefusal.length || !await reload.isVisible() || bridge.stats.sseOpenCount !== 0) {
        faults.push('Late shared response or timer re-armed a refused document');
      }
      await Promise.all([
        page.waitForResponse(r => r.request().isNavigationRequest() && new URL(r.url()).pathname === encodedWorker && r.ok()),
        reload.click(),
      ]);
      await waitForPageReady(page);
      await page.locator(`[data-am-drawer][data-agent-id="${routedWorker}"]`).waitFor();
      await page.waitForFunction(() => window.__ceSseStreams.at(-1)?.readyState === EventSource.OPEN, null, { timeout: 5000 });

      const encodedHan = '/agents/' + encodeURIComponent(longHan);
      const hanLink = page.locator(`.am3-n[data-id="${longHan}"]`);
      if (await hanLink.getAttribute('href') !== encodedHan || encodedHan.length <= 1536) {
        faults.push('Long Han board identity lost its exact supported href');
      }
      const coldHan = await page.goto(bridge.baseUrl + encodedHan, { waitUntil: 'domcontentloaded' });
      await page.locator(`[data-am-drawer][data-agent-id="${longHan}"]`).waitFor();
      if (coldHan.status() !== 200 || !(await page.locator('[data-am-drawer] h3').textContent()).includes('Han folder worker')) {
        faults.push('Cold authenticated Han drawer did not load the exact board identity');
      }

      for (const e of mpaPageErrors) faults.push(`real-live1 mpa pageerror: ${e}`);
      for (const e of diag.consoleErrors) faults.push(`real-live1 console.error: ${e}`);
      for (const e of diag.failedAssets) {
        // Page hide and refusal deliberately abort the three Workboard reads.
        if (!/GET .*\/api\/om\?view=(?:agents|answers|board(?:&fresh=1)?) \(net::ERR_ABORTED\)$/.test(e)) {
          faults.push(`real-live1 asset: ${e}`);
        }
      }
      for (const e of diag.originViolations) faults.push(`real-live1 origin: ${e}`);
    } finally {
      bridge.setHook(null);
      bridge.closeAllSse();
      await ctx.close();
    }

    // 2. Genuine SSE CommsTailer events (coordinator + worker reused handles, gone receiver, distinct kinds,
    //    D57 motion & reduced motion) streamed from real App.api_om_comms_stream.
    for (const reduced of [false, true]) {
      await sync.call('reset_comms_empty');
      const { ctx: c2, page: p2, diag: d2 } = await openRealServerPage(browser, bridge, '/agents', {
        width: 1440, height: 900, reducedMotion: reduced ? 'reduce' : 'no-preference',
      });
      try {
        await p2.waitForFunction(() => window.__ceSseStreams.at(-1)?.readyState === EventSource.OPEN, null, { timeout: 5000 });
        await sync.call('publish_comms_batch_stale_and_gone');
        await p2.waitForFunction(() => window.__ceSseMessageCount >= 3, null, { timeout: 5000 });
        if (await p2.locator('.am-log-row').count()) {
          faults.push(`R4/a7 unattributed stale/gone events erroneously inserted log rows (${reduced})`);
        }
        if (await p2.locator('.am3-pill, .am3-sig .head').count()) {
          faults.push(`R3/a3.2 stale coordinator/worker or gone receiver animated (${reduced})`);
        }

        await sync.call('publish_comms_batch_live');
        await p2.getByText('LIVE_NEW_RUN_DONE', { exact: true }).waitFor({ timeout: 5000 });
        const packet = p2.locator('.am3-sig .head');
        if (!reduced) await packet.first().waitFor({ timeout: 5000 });
        else if (await packet.count()) faults.push('D57 reduced motion animated a packet');
        await p2.locator('.am3-pill.k-worker_done[data-to="orca:os:coord:l1"]').first().waitFor({ timeout: 5000 });
        await p2.getByText('DECISION_QUESTION', { exact: true }).waitFor({ timeout: 5000 });
        const evRes = await p2.evaluate(() => ({
          flying: document.querySelectorAll('.am3-sig .head').length,
          hasEsc: Boolean(document.querySelector('.am-log-row .lk.k-escalation')),
          hasQ: Boolean(document.querySelector('.am-log-row .lk.k-question')),
          hasDone: Boolean(document.querySelector('.am-log-row .lk.k-worker_done')),
        }));
        if (!evRes.hasEsc || !evRes.hasQ || !evRes.hasDone) faults.push(`R2 a7.4 kinds merged: ${JSON.stringify(evRes)}`);
        if (reduced && evRes.flying !== 0) faults.push('D57 reduced motion animated a later packet');
        for (const d of d2.all()) faults.push(`real-live2(${reduced}) diag: ${d}`);
      } finally {
        bridge.closeAllSse();
        await c2.close();
      }
    }

    // 3. a3.9: Folded / hidden recipient delivery on narrow viewport (exact drawn receiver rule).
    await sync.call('reset_comms_empty');
    await sync.call('set_mode', { mode: 'folded' });
    const { ctx: c3, page: p3, diag: d3 } = await openRealServerPage(browser, bridge, '/agents', {
      width: 411, height: 793, touch: true,
    });
    try {
      await p3.waitForFunction(() => window.__ceSseStreams.at(-1)?.readyState === EventSource.OPEN, null, { timeout: 5000 });
      const foldedCheck = await p3.evaluate(hid => {
        const m = document.querySelector('.am3')._am;
        return {
          inModel: Boolean(m.full ? m.full.byId.has(hid) : m.M.byId.has(hid)),
          drawnDirectly: m.els.has(hid),
          visTarget: m.vis(hid),
        };
      }, hiddenWorker);
      if (foldedCheck.drawnDirectly || !foldedCheck.visTarget || foldedCheck.visTarget === hiddenWorker) {
        faults.push(`a3.9 folded fixture did not fold hiddenWorker: ${JSON.stringify(foldedCheck)}`);
      }
      await sync.call('publish_comms_hidden_worker');
      await p3.getByText('HIDDEN_FOLDED_DISPATCH', { exact: true }).waitFor({ timeout: 5000 });
      if (await p3.locator('.am3-pill, .am3-sig .head').count()) {
        faults.push('a3.9 hidden/folded recipient erroneously landed a pill or packet on folded ancestor');
      }
      for (const d of d3.all()) faults.push(`folded diag: ${d}`);
    } finally {
      bridge.closeAllSse();
      await c3.close();
    }

    // 4. a3.10: Four-page working-count predicate across REAL App.route (/, /agents, /releases, /steps)
    //    driven by REAL board._page_agents() writer output.
    await sync.call('set_mode', { mode: 'writer_count' });
    for (const [route, readySel] of [
      ['/', '[data-ce-mount="dashboard"] .sub-tabs .sub-tab'],
      ['/agents', '.am3 .am3-n'],
      ['/releases', '[data-ce-mount="releases-page"] .sub-tabs .sub-tab'],
      ['/steps', '[data-ce-mount="steps-page"] .sub-tabs .sub-tab'],
    ]) {
      const { ctx: wCtx, page: wPage, diag: wDiag } = await openRealServerPage(browser, bridge, route, {
        width: 1440, height: 900, waitForCard: false,
      });
      try {
        await wPage.locator(readySel).first().waitFor({ timeout: 10000 });
        await wPage.waitForFunction(() => /\d+\s+working/.test(document.querySelector('.utb-ctl-main')?.textContent || ''), null, { timeout: 10000 });
        const counts = await wPage.evaluate(() => {
          const ctlText = (document.querySelector('.utb-ctl-main')?.textContent || '').replace(/\s+/g, ' ').trim();
          const agentsTab = [...document.querySelectorAll('.sub-tabs .sub-tab')]
            .find(b => b.querySelector('.tw')?.textContent?.trim() === 'Agents');
          const tabCount = agentsTab?.querySelector('.cnt')?.textContent?.trim() || '';
          const system = [...document.querySelectorAll('.sub-tabs .sub-tab')].find(tab => tab.querySelector('.tw')?.textContent === 'System');
          return { ctlText, tabCount, systemCount: Boolean(system?.querySelector('.cnt')), systemLabel: system?.getAttribute('aria-label') };
        });
        if (!counts.ctlText.includes('5 working') || counts.tabCount !== '5') {
          faults.push(`a3.10 real-server working-count ${route}: expected 5 working & tab 5, got ${JSON.stringify(counts)}`);
        }
        for (const d of wDiag.all()) faults.push(`working-count ${route} diag: ${d}`);
        if (route === '/agents') {
          if (counts.systemCount || counts.systemLabel !== 'System') faults.push('D44 System tab has a badge or invalid accessible name');
          await Promise.all([
            wPage.waitForURL(bridge.baseUrl + '/system'),
            wPage.getByRole('navigation', { name: 'Work views' }).getByRole('link', { name: 'System', exact: true }).click(),
          ]);
          await waitForPageReady(wPage);
          await wPage.locator('[data-ce-mount="system-network"]').waitFor();
          for (const d of wDiag.originViolations) faults.push(`System tab navigation: ${d}`);
        }
      } finally {
        bridge.closeAllSse();
        await wCtx.close();
      }
    }


    if (bridge.stats.previewsRequests !== 0) {
      faults.push(`unexpected /api/previews reads: ${bridge.stats.previewsRequests}`);
    }
  } finally {
    sync.close();
    await browser.close();
    await bridge.close();
  }
  console.log(JSON.stringify({ subcommand: 'real-live', faults }));
  if (faults.length) process.exit(1);
}

async function cmdRestartExpiry() {
  const cfg = JSON.parse(process.argv[3]);
  const sync = createSyncClient();
  const bridge = await startUnixBridgeServer(cfg);
  const { chromium } = loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable(), headless: true });
  const faults = [];

  let firstPaint;
  let releaseFirstRead;
  try {
    let firstReadRequested;
    const firstReadHeld = new Promise(resolve => { firstReadRequested = resolve; });
    const firstReadGate = new Promise(resolve => { releaseFirstRead = resolve; });
    bridge.setHook(async url => {
      if (url.pathname === '/api/om' && url.searchParams.get('view') === 'agents') {
        firstReadRequested();
        await firstReadGate;
      }
      return null;
    });
    const { ctx, page, diag } = await openRealServerPage(browser, bridge, cfg.encodedLead, {
      width: 1440, height: 900, waitForCard: false, waitForData: false,
    });
    try {
      await firstReadHeld;
      await page.waitForFunction(() => performance.getEntriesByName('first-contentful-paint').length > 0
        && document.querySelector('.utb')?.getBoundingClientRect().height > 0, null, { timeout: 8000 });
      firstPaint = await page.evaluate(() => {
        const bar = document.querySelector('.utb');
        const css = getComputedStyle(bar);
        const [contentful] = performance.getEntriesByName('first-contentful-paint');
        return {
          barHeight: bar.getBoundingClientRect().height,
          display: css.display,
          background: css.backgroundColor,
          firstContentfulPaintMs: contentful.startTime,
          busy: document.querySelector('[data-ce-mount="agents-page"]').getAttribute('aria-busy'),
          drawnCards: document.querySelectorAll('.am3-n').length,
          dataReady: document.documentElement.dataset.ready === '1',
          streams: window.__ceSseStreams.length,
        };
      });
      const frame = await page.screenshot();
      firstPaint.frameSha256 = createHash('sha256').update(frame).digest('hex');
      const response = bridge.stats.htmlCsps.find(h => h.path === cfg.encodedLead);
      firstPaint.csp = response?.csp;
      if (firstPaint.barHeight !== 40 || firstPaint.display !== 'flex' || firstPaint.background === 'rgba(0, 0, 0, 0)'
          || firstPaint.busy !== 'true' || firstPaint.drawnCards || firstPaint.dataReady || firstPaint.streams
          || response?.status !== 200 || !response.csp.includes("style-src 'self'") || response.csp.includes("'unsafe-inline'")) {
        faults.push(`Agents first paint was not a styled, CSP-bound shell during the held read: ${JSON.stringify(firstPaint)}`);
      }
      await page.clock.install({ time: FIXTURE_CLOCK.epochMs });
      bridge.setHook(null);
      releaseFirstRead();
      await waitForPageReady(page);
      await page.locator('[data-am-drawer]').waitFor({ timeout: 5000 });
      await page.waitForFunction(() => /snapshot/.test(document.querySelector('.utb-status')?.textContent || ''), null, { timeout: 5000 });
      await page.evaluate(() => {
        window.__sawAuthDenied = false;
        new MutationObserver(() => {
          if (document.querySelector('[data-am-auth-denied]')) window.__sawAuthDenied = true;
        }).observe(document.body, { childList: true, subtree: true, attributes: true });
      });

      // 1. Persisted session survives an install restart (server restarts while one poll returns 503).
      let restarted = false;
      bridge.setHook(async url => {
        if (!restarted && url.pathname === '/api/om' && url.searchParams.get('view') === 'agents') {
          restarted = true;
          await sync.call('restart_ui');
          return { status: 503 };
        }
        return null;
      });
      const restartFail = page.waitForResponse(r => new URL(r.url()).searchParams.get('view') === 'agents' && r.status() === 503);
      await page.clock.fastForward(30_000);
      await restartFail;
      bridge.setHook(null);
      const recovered = page.waitForResponse(r => new URL(r.url()).searchParams.get('view') === 'agents' && r.ok());
      await page.clock.fastForward(30_000);
      await recovered;
      await page.waitForFunction(() => /snapshot/.test(document.querySelector('.utb-status')?.textContent || '')
        && window.__ceSseStreams.at(-1)?.readyState === EventSource.OPEN, null, { timeout: 5000 });
      if (await page.evaluate(() => window.__sawAuthDenied)) {
        faults.push('WarmPaint port: install restart triggered auth denial instead of keeping persisted session');
      }

      // 2. Session expiry (13h later on real server): next poll returns real 403 -> clears map, shows Reload;
      //    clicking Reload mints a fresh session on the real server and restores the live Agent Map.
      await sync.call('expire_session');
      const expiredResp = page.waitForResponse(r => new URL(r.url()).pathname === '/api/om' && r.status() === 403);
      await page.clock.fastForward(30_000);
      await expiredResp;
      await page.getByText('Session authorization required', { exact: false }).waitFor({ timeout: 5000 });
      if (await page.locator('[data-am-split]').count() !== 0 || bridge.stats.sseOpenCount !== 0) {
        faults.push('WarmPaint port: expired session did not clear map and close SSE');
      }
      const reloadLink = page.getByRole('link', { name: 'Reload', exact: true });
      await reloadLink.waitFor({ timeout: 5000 });
      if (await reloadLink.getAttribute('href') !== cfg.encodedLead) faults.push('Expiry Reload lost the encoded drawer URL');
      await page.clock.fastForward(60_000);
      if (!await reloadLink.isVisible() || bridge.stats.sseOpenCount !== 0) faults.push('Expiry refusal re-armed without Reload');
      await Promise.all([
        page.waitForResponse(r => r.request().isNavigationRequest() && new URL(r.url()).pathname === cfg.encodedLead && r.ok()),
        reloadLink.click(),
      ]);
      await waitForPageReady(page);
      await page.locator('[data-am-drawer][data-agent-id="role:os/lead"]').waitFor({ timeout: 5000 });
      if (await page.locator('[data-am-auth-denied]').count() !== 0) {
        faults.push('Reload after expiry did not clear the refusal');
      }
      const pageErrors = diag.pageErrors.filter(e => e !== 'Transition was aborted because of invalid state. ViewTransition opt-in disabled');
      if (diag.originViolations.length || pageErrors.length) {
        faults.push(`Unexpected errors during first paint, restart or Reload: ${JSON.stringify({ origin: diag.originViolations, page: pageErrors })}`);
      }
    } finally {
      bridge.setHook(null);
      bridge.closeAllSse();
      await ctx.close();
    }
  } finally {
    releaseFirstRead?.();
    sync.close();
    await browser.close();
    await bridge.close();
  }
  console.log(JSON.stringify({ subcommand: 'restart-expiry', firstPaint, faults }));
  if (faults.length) process.exit(1);
}

async function cmdRetainedLog() {
  const cfg = JSON.parse(process.argv[3] || '{}');
  const sync = createSyncClient();
  const bridge = await startUnixBridgeServer(cfg);
  const { chromium } = loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable(), headless: true });
  const faults = [];
  try {
    // Hold SSE on cold start so we prove the snapshot log renders BEFORE SSE opens.
    let releaseSse = null;
    let sseHeld = true;
    const sseGatePromise = new Promise(resolve => { releaseSse = resolve; });
    const { ctx, page, diag } = await openRealServerPage(browser, bridge, cfg.encodedLead, {
      width: 1440, height: 900,
      sseGate: () => (sseHeld ? sseGatePromise : Promise.resolve()),
    });
    try {
      await page.locator('[data-am-drawer][data-agent-id="role:os/lead"]').waitFor({ timeout: 5000 });
      await page.locator('.am-log-row').first().waitFor({ timeout: 5000 });

      // Phase 1: Cold start BEFORE releasing SSE.
      const beforeSse = await page.evaluate(() => ({
        sseOpen: window.__ceSseStreams.some(s => s.readyState === EventSource.OPEN),
        msgs: [...document.querySelectorAll('.am-log-row .lm')].map(el => el.textContent || ''),
        lastMsg: document.querySelector('[data-am-drawer] .oh-out')?.textContent || '',
      }));
      const expectedRetained = ['retained-10', 'retained-9', 'retained-8', 'retained-7', 'retained-6', 'retained-5'];
      if (beforeSse.sseOpen) {
        faults.push('Cold start check expected SSE to still be held before release');
      }
      if (JSON.stringify(beforeSse.msgs) !== JSON.stringify(expectedRetained)) {
        faults.push(`Cold start before SSE failed: expected ${JSON.stringify(expectedRetained)}, got ${JSON.stringify(beforeSse.msgs)}`);
      }
      if (!beforeSse.lastMsg.includes('retained-10')) {
        faults.push(`Cold start before SSE drawer Last message mismatch: ${JSON.stringify(beforeSse.lastMsg)}`);
      }

      // Instrument live signal/pill calls on the mounted AgentMap before releasing SSE.
      await page.evaluate(() => {
        const am = document.querySelector('.am3')?._am;
        window.__ceSignalHits = 0;
        if (am) {
          const origSignal = am.signal.bind(am);
          const origPill = am.pill.bind(am);
          am.signal = (...args) => { window.__ceSignalHits++; return origSignal(...args); };
          am.pill = (...args) => { window.__ceSignalHits++; return origPill(...args); };
        }
      });

      // Phase 1b (Ordinary snapshot-first path): First non-replay delivery of an ALREADY-in-snapshot event
      // (msg_10 / seq 10, never seeded via SSE replay) must drive a live signal ONCE while keeping the row unique;
      // second delivery stays silent.
      const afterSnapLive = await page.evaluate(() => {
        const es = window.__ceSseStreams.at(-1);
        const evPayload = JSON.stringify({
          seq: 10,
          id: 'msg_10',
          ts: '2026-12-03T08:10:00Z',
          source: 'orca',
          kind: 'status',
          raw_type: 'status',
          priority: 'normal',
          replay: false,
          from: { id: 'lead:os', role: 'lead', label: 'os', handle: 'term_lead', observed_handle: 'term_lead' },
          to: { id: 'director', role: 'director', label: '★ Director', handle: 'term_dir', observed_handle: 'term_dir' },
          summary: 'retained-10',
          meta: { run_id: 'run_live' },
        });
        es.onmessage({ data: evPayload });
        const afterFirst = {
          hits: window.__ceSignalHits,
          msgs: [...document.querySelectorAll('.am-log-row .lm')].map(el => el.textContent || ''),
        };
        es.onmessage({ data: evPayload });
        const afterSecond = {
          hits: window.__ceSignalHits,
          msgs: [...document.querySelectorAll('.am-log-row .lm')].map(el => el.textContent || ''),
        };
        return { afterFirst, afterSecond };
      });
      if (afterSnapLive.afterFirst.hits !== 1) {
        faults.push(`First non-replay delivery of snapshot-only event must fire 1 live signal, got ${afterSnapLive.afterFirst.hits}`);
      }
      if (JSON.stringify(afterSnapLive.afterFirst.msgs) !== JSON.stringify(expectedRetained)) {
        faults.push(`Snapshot-only non-replay delivery must keep rows unique: ${JSON.stringify(afterSnapLive.afterFirst.msgs)}`);
      }
      if (afterSnapLive.afterSecond.hits !== 1) {
        faults.push(`Duplicate non-replay delivery must not fire a second live signal, got ${afterSnapLive.afterSecond.hits}`);
      }

      // Phase 2: Release SSE and allow initial replay burst (seq 1..10) to settle silently.
      sseHeld = false;
      releaseSse();
      await page.waitForFunction(() => window.__ceSseStreams.at(-1)?.readyState === EventSource.OPEN, null, { timeout: 5000 });
      await page.waitForTimeout(300);

      const afterReplay = await page.evaluate(() => ({
        msgs: [...document.querySelectorAll('.am-log-row .lm')].map(el => el.textContent || ''),
        lastMsg: document.querySelector('[data-am-drawer] .oh-out')?.textContent || '',
        signalHits: window.__ceSignalHits,
      }));
      if (JSON.stringify(afterReplay.msgs) !== JSON.stringify(expectedRetained)) {
        faults.push(`Monotone newest-first cap or replay dedup failed: expected ${JSON.stringify(expectedRetained)}, got ${JSON.stringify(afterReplay.msgs)}`);
      }
      if (!afterReplay.lastMsg.includes('retained-10')) {
        faults.push(`Selected agent Last message drawer did not show newest retained message: ${JSON.stringify(afterReplay.lastMsg)}`);
      }
      if (afterReplay.signalHits !== 1) {
        faults.push(`Replay burst must stay silent (keep signalHits at 1), got ${afterReplay.signalHits}`);
      }

      // Phase 4: Append live seq 11 to comms.ndjson and verify SSE delivers it at top, fires live signal, and updates Last message.
      await sync.call('append_live_event');
      await page.getByText('live-11', { exact: true }).waitFor({ timeout: 5000 });
      const afterLive = await page.evaluate(() => ({
        msgs: [...document.querySelectorAll('.am-log-row .lm')].map(el => el.textContent || ''),
        lastMsg: document.querySelector('[data-am-drawer] .oh-out')?.textContent || '',
        signalHits: window.__ceSignalHits,
      }));
      const expectedAfterLive = ['live-11', 'retained-10', 'retained-9', 'retained-8', 'retained-7', 'retained-6'];
      if (JSON.stringify(afterLive.msgs) !== JSON.stringify(expectedAfterLive)) {
        faults.push(`Live arrival did not maintain monotone newest-first cap of 6: ${JSON.stringify(afterLive.msgs)}`);
      }
      if (!afterLive.lastMsg.includes('live-11')) {
        faults.push(`Last message drawer did not update on live arrival: ${JSON.stringify(afterLive.lastMsg)}`);
      }
      if (afterLive.signalHits !== 2) {
        faults.push(`Expected 2 total live signals after live-11, got ${afterLive.signalHits}`);
      }

      const triggerReconnectRefresh = async () => {
        const resp = page.waitForResponse(r => r.url().includes('/api/om?view=agents') && r.status() === 200, { timeout: 10000 });
        bridge.closeAllSse();
        await page.evaluate(() => {
          const s = window.__ceSseStreams.at(-1);
          if (s) window.__ceSseOnError(s._id, false);
        });
        await resp;
        await page.waitForTimeout(200);
      };

      // Phase 5 (Finding 3): Fresh refresh with missing log (native halt) removes snapshot rows while preserving still-valid live SSE row.
      await sync.call('publish_native_halted');
      await triggerReconnectRefresh();
      const afterHalted = await page.evaluate(() => ({
        msgs: [...document.querySelectorAll('.am-log-row .lm')].map(el => el.textContent || ''),
        lastMsg: document.querySelector('[data-am-drawer] .oh-out')?.textContent || '',
      }));
      if (JSON.stringify(afterHalted.msgs) !== JSON.stringify(['live-11'])) {
        faults.push(`Fresh missing-log (native halt) refresh did not remove snapshot rows: ${JSON.stringify(afterHalted.msgs)}`);
      }

      // Phase 6 (Finding 3): Fresh refresh with occupant replacement / proof change (term_lead -> term_lead_new)
      // removes retained former-occupant rows, updates drawer, and SSE replay cannot reattach former occupant mail.
      await sync.call('publish_replaced_lead');
      await triggerReconnectRefresh();
      const afterReplaced = await page.evaluate(() => ({
        msgs: [...document.querySelectorAll('.am-log-row .lm')].map(el => el.textContent || ''),
        drawerText: document.querySelector('[data-am-drawer]')?.textContent || '',
      }));
      if (afterReplaced.msgs.length !== 0) {
        faults.push(`Occupant proof change did not remove former-occupant log rows: ${JSON.stringify(afterReplaced.msgs)}`);
      }
      if (!afterReplaced.drawerText.includes('No mail from this agent in this session.')) {
        faults.push(`Occupant proof change did not clear drawer Last message: ${JSON.stringify(afterReplaced.drawerText)}`);
      }

      // Fresh cold load against replaced occupant + full SSE replay (seq 1..11 from term_lead + seq 12 legacy no-observed_handle): must stay empty!
      await page.goto(bridge.baseUrl + cfg.encodedLead, { waitUntil: 'domcontentloaded' });
      await page.locator('[data-am-drawer][data-agent-id="role:os/lead"]').waitFor({ timeout: 5000 });
      await page.waitForFunction(() => window.__ceSseStreams.at(-1)?.readyState === EventSource.OPEN, null, { timeout: 5000 });
      await page.waitForTimeout(300);
      const afterReplayReplaced = await page.evaluate(() => ({
        msgs: [...document.querySelectorAll('.am-log-row .lm')].map(el => el.textContent || ''),
        drawerText: document.querySelector('[data-am-drawer]')?.textContent || '',
      }));
      if (afterReplayReplaced.msgs.length !== 0) {
        faults.push(`SSE replay reattached former-occupant or legacy mail to replaced card: ${JSON.stringify(afterReplayReplaced.msgs)}`);
      }
      if (!afterReplayReplaced.drawerText.includes('No mail from this agent in this session.') || afterReplayReplaced.drawerText.includes('legacy-prior-occupant')) {
        faults.push(`SSE replay reattached former-occupant or legacy drawer Last message: ${JSON.stringify(afterReplayReplaced.drawerText)}`);
      }

      // Live event from the NEW occupant (term_lead_new) appears in log and drawer.
      await sync.call('append_new_occupant_event');
      await page.getByText('live-12-new', { exact: true }).waitFor({ timeout: 5000 });
      const afterNewOccupant = await page.evaluate(() => ({
        msgs: [...document.querySelectorAll('.am-log-row .lm')].map(el => el.textContent || ''),
        lastMsg: document.querySelector('[data-am-drawer] .oh-out')?.textContent || '',
      }));
      if (JSON.stringify(afterNewOccupant.msgs) !== JSON.stringify(['live-12-new'])) {
        faults.push(`New occupant live event did not appear: ${JSON.stringify(afterNewOccupant.msgs)}`);
      }
      if (!afterNewOccupant.lastMsg.includes('live-12-new')) {
        faults.push(`New occupant drawer Last message did not update: ${JSON.stringify(afterNewOccupant.lastMsg)}`);
      }

      // Phase 7 (a6 Finding 5): Short-reconnect replay:false legacy resolved-only row (no observed_handle)
      // must be omitted from Log and Last message while leaving live packet/pill delivery unaffected on the live path.
      const afterShortReconnect = await page.evaluate(() => {
        const am = document.querySelector('.am3')?._am;
        let hits = 0;
        if (am) {
          const origSignal = am.signal.bind(am);
          const origPill = am.pill.bind(am);
          am.signal = (...args) => { hits++; return origSignal(...args); };
          am.pill = (...args) => { hits++; return origPill(...args); };
        }
        const es = window.__ceSseStreams.at(-1);
        es.onmessage({
          data: JSON.stringify({
            seq: 130,
            id: 'msg_legacy_short_reconnect',
            ts: '2026-12-03T08:18:10Z',
            source: 'orca',
            kind: 'status',
            raw_type: 'status',
            priority: 'normal',
            replay: false,
            from: { id: 'lead:os', role: 'lead', label: 'os', handle: 'term_lead_new' },
            to: { id: 'director', role: 'director', label: '★ Director', handle: 'term_dir' },
            summary: 'legacy-short-reconnect',
            meta: { run_id: 'run_live' },
          }),
        });
        return {
          hits,
          msgs: [...document.querySelectorAll('.am-log-row .lm')].map(el => el.textContent || ''),
          lastMsg: document.querySelector('[data-am-drawer] .oh-out')?.textContent || '',
        };
      });
      if (afterShortReconnect.hits !== 1) {
        faults.push(`Short-reconnect legacy replay:false must still deliver live packet on the live path, got ${afterShortReconnect.hits}`);
      }
      if (afterShortReconnect.msgs.includes('legacy-short-reconnect')) {
        faults.push(`Short-reconnect legacy replay:false leaked into Session Log: ${JSON.stringify(afterShortReconnect.msgs)}`);
      }
      if (!afterShortReconnect.lastMsg.includes('live-12-new') || afterShortReconnect.lastMsg.includes('legacy-short-reconnect')) {
        faults.push(`Short-reconnect legacy replay:false mutated drawer Last message: ${JSON.stringify(afterShortReconnect.lastMsg)}`);
      }

      // Phase 7b (a7): Unattributed replay:false event (unknown sender with observed_handle) must NOT
      // insert a Session Log row (allowUnattributed removed), while still delivering its live pill/packet.
      const afterUnattributedLive = await page.evaluate(() => {
        const am = document.querySelector('.am3')?._am;
        let hits = 0;
        if (am) {
          const origSignal = am.signal.bind(am);
          const origPill = am.pill.bind(am);
          am.signal = (...args) => { hits++; return origSignal(...args); };
          am.pill = (...args) => { hits++; return origPill(...args); };
        }
        const es = window.__ceSseStreams.at(-1);
        es.onmessage({
          data: JSON.stringify({
            seq: 131,
            id: 'msg_unattributed_live',
            ts: '2026-12-03T08:18:15Z',
            source: 'orca',
            kind: 'status',
            raw_type: 'status',
            priority: 'normal',
            replay: false,
            from: { id: 'builder:ctx_unlisted', role: 'builder', label: 'Unlisted worker', handle: 'term_unlisted', observed_handle: 'term_unlisted' },
            to: { id: 'director', role: 'director', label: '★ Director', handle: 'term_dir', observed_handle: 'term_dir' },
            summary: 'unattributed-live-msg',
            meta: {},
          }),
        });
        return {
          hits,
          msgs: [...document.querySelectorAll('.am-log-row .lm')].map(el => el.textContent || ''),
        };
      });
      if (afterUnattributedLive.hits !== 1) {
        faults.push(`Unattributed replay:false must still deliver live pill/packet, got ${afterUnattributedLive.hits}`);
      }
      if (afterUnattributedLive.msgs.includes('unattributed-live-msg')) {
        faults.push(`Unattributed replay:false leaked into Session Log: ${JSON.stringify(afterUnattributedLive.msgs)}`);
      }

      // Phase 8 (a6 Finding 4): Native gone/departure fence at same-second ordering prunes matching Log and
      // Drawer Last message in the same update while keeping unrelated retained row; later fresh snapshot and
      // replay must never resurrect the fenced endpoint.
      await sync.call('publish_fence_worker');
      await page.goto(bridge.baseUrl + cfg.encodedWorker, { waitUntil: 'domcontentloaded' });
      await page.locator('[data-am-drawer][data-agent-id="builder:ctx_w"]').waitFor({ timeout: 5000 });
      await page.waitForFunction(() => window.__ceSseStreams.at(-1)?.readyState === EventSource.OPEN, null, { timeout: 5000 });
      await page.waitForTimeout(250);
      const beforeFence = await page.evaluate(() => ({
        msgs: [...document.querySelectorAll('.am-log-row .lm')].map(el => el.textContent || ''),
        lastMsg: document.querySelector('[data-am-drawer] .oh-out')?.textContent || '',
      }));
      if (!beforeFence.msgs.includes('worker-same-sec') || !beforeFence.msgs.includes('live-12-new')) {
        faults.push(`Before fence expected worker-same-sec and live-12-new, got ${JSON.stringify(beforeFence.msgs)}`);
      }
      if (!beforeFence.lastMsg.includes('worker-same-sec')) {
        faults.push(`Before fence worker drawer Last message mismatch: ${JSON.stringify(beforeFence.lastMsg)}`);
      }

      // Phase 8a (a9 Finding 2): Native duplicated synthesized dispatch ID ('dispatch:ctx_w') with fresh seq
      // after SSE replay (ready worker re-enters top-50) must NOT fire a new pill/packet or duplicate rows.
      await page.evaluate(() => {
        const am = document.querySelector('.am3')?._am;
        const es = window.__ceSseStreams.at(-1);
        window.__ceDispatchHits = 0;
        window.__ceSeenDispatchSeqs = [];
        if (am) {
          const origSignal = am.signal.bind(am);
          const origPill = am.pill.bind(am);
          am.signal = (...args) => { window.__ceDispatchHits++; return origSignal(...args); };
          am.pill = (...args) => { window.__ceDispatchHits++; return origPill(...args); };
        }
        if (es && typeof es.onmessage === 'function') {
          const origOnMessage = es.onmessage;
          es.onmessage = event => {
            try {
              const parsed = JSON.parse(event.data);
              if (parsed?.id === 'dispatch:ctx_w' && Number.isInteger(parsed.seq)) {
                window.__ceSeenDispatchSeqs.push(parsed.seq);
              }
            } catch {}
            return origOnMessage(event);
          };
        }
      });
      const reentry = await sync.call('reenter_ready_worker_top50');
      await page.waitForFunction(
        targetSeq => Array.isArray(window.__ceSeenDispatchSeqs) && window.__ceSeenDispatchSeqs.includes(targetSeq),
        reentry.dupSeq,
        { timeout: 5000 },
      );
      await page.waitForTimeout(200);
      const afterReentry = await page.evaluate(() => ({
        hits: window.__ceDispatchHits,
        msgs: [...document.querySelectorAll('.am-log-row .lm')].map(el => el.textContent || ''),
      }));
      if (afterReentry.hits !== 0) {
        faults.push(`Duplicated synthesized dispatch ID with fresh seq after replay must fire 0 pills, got ${afterReentry.hits}`);
      }
      if (afterReentry.msgs.filter(m => m === 'Ready worker dispatch').length > 1) {
        faults.push(`Duplicated synthesized dispatch ID duplicated Session Log rows: ${JSON.stringify(afterReentry.msgs)}`);
      }

      // Deliver native same-second gone roster update: must prune matching Log + Last message in same update.
      await sync.call('publish_roster_worker_gone');
      await page.waitForFunction(() => {
        const msgs = [...document.querySelectorAll('.am-log-row .lm')].map(el => el.textContent || '');
        const drawer = document.querySelector('[data-am-drawer]')?.textContent || '';
        return !msgs.includes('worker-same-sec') && drawer.includes('No mail from this agent in this session.');
      }, null, { timeout: 5000 });
      const afterFenceSameUpdate = await page.evaluate(() => ({
        msgs: [...document.querySelectorAll('.am-log-row .lm')].map(el => el.textContent || ''),
        drawerText: document.querySelector('[data-am-drawer]')?.textContent || '',
      }));
      if (!afterFenceSameUpdate.msgs.includes('live-12-new')) {
        faults.push(`Departure fence dropped unrelated retained row: ${JSON.stringify(afterFenceSameUpdate.msgs)}`);
      }

      // Fresh snapshot refresh (still carrying pre-departure worker-same-sec in tab.log) + SSE replay must NOT resurrect.
      await triggerReconnectRefresh();
      await page.waitForTimeout(250);
      const afterFenceRefresh = await page.evaluate(() => ({
        msgs: [...document.querySelectorAll('.am-log-row .lm')].map(el => el.textContent || ''),
        drawerText: document.querySelector('[data-am-drawer]')?.textContent || '',
      }));
      if (afterFenceRefresh.msgs.includes('worker-same-sec') || !afterFenceRefresh.msgs.includes('live-12-new')) {
        faults.push(`Departure fence resurrected on fresh snapshot/replay: ${JSON.stringify(afterFenceRefresh.msgs)}`);
      }
      if (!afterFenceRefresh.drawerText.includes('No mail from this agent in this session.')) {
        faults.push(`Departure fence resurrected drawer Last message on refresh: ${JSON.stringify(afterFenceRefresh.drawerText)}`);
      }

      // Phase 9 (a6 Findings 2-3): Real writer companion loss for direct resident and enriched Board workers.
      // Previously mounted refresh prunes direct resident row; cold mount + replay never re-adds either.
      await sync.call('publish_companion_active');
      await page.goto(bridge.baseUrl + cfg.encodedResident, { waitUntil: 'domcontentloaded' });
      await page.locator('[data-am-drawer][data-agent-id="builder:ctx_res"]').waitFor({ timeout: 5000 });
      await page.waitForFunction(() => window.__ceSseStreams.at(-1)?.readyState === EventSource.OPEN, null, { timeout: 5000 });
      await page.waitForTimeout(250);
      const beforeCompLoss = await page.evaluate(() => ({
        msgs: [...document.querySelectorAll('.am-log-row .lm')].map(el => el.textContent || ''),
        lastMsg: document.querySelector('[data-am-drawer] .oh-out')?.textContent || '',
      }));
      if (!beforeCompLoss.msgs.includes('resident-msg') || beforeCompLoss.msgs.includes('enriched-roster-msg')) {
        faults.push(`Before companion loss expected resident-msg and no enriched-roster-msg, got ${JSON.stringify(beforeCompLoss.msgs)}`);
      }
      if (!beforeCompLoss.lastMsg.includes('resident-msg')) {
        faults.push(`Before companion loss resident drawer Last message mismatch: ${JSON.stringify(beforeCompLoss.lastMsg)}`);
      }

      // Drop companion on disk and refresh previously mounted page: resident-msg pruned, replay never re-adds.
      await sync.call('drop_companion');
      await triggerReconnectRefresh();
      await page.waitForTimeout(250);
      const afterCompLossMounted = await page.evaluate(() => ({
        msgs: [...document.querySelectorAll('.am-log-row .lm')].map(el => el.textContent || ''),
        drawerText: document.querySelector('[data-am-drawer]')?.textContent || '',
      }));
      if (afterCompLossMounted.msgs.includes('resident-msg') || afterCompLossMounted.msgs.includes('enriched-roster-msg')
          || !afterCompLossMounted.msgs.includes('live-12-new')) {
        faults.push(`Mounted companion loss failed: ${JSON.stringify(afterCompLossMounted.msgs)}`);
      }
      if (!afterCompLossMounted.drawerText.includes('No mail from this agent in this session.')) {
        faults.push(`Mounted companion loss did not clear resident drawer Last message: ${JSON.stringify(afterCompLossMounted.drawerText)}`);
      }

      // Cold mount against companion-lost snapshot + full SSE replay: neither direct nor enriched row re-added.
      await page.goto(bridge.baseUrl + cfg.encodedResident, { waitUntil: 'domcontentloaded' });
      await page.locator('[data-am-drawer][data-agent-id="builder:ctx_res"]').waitFor({ timeout: 5000 });
      await page.waitForFunction(() => window.__ceSseStreams.at(-1)?.readyState === EventSource.OPEN, null, { timeout: 5000 });
      await page.waitForTimeout(300);
      const afterCompLossCold = await page.evaluate(() => ({
        msgs: [...document.querySelectorAll('.am-log-row .lm')].map(el => el.textContent || ''),
        drawerText: document.querySelector('[data-am-drawer]')?.textContent || '',
      }));
      if (afterCompLossCold.msgs.includes('resident-msg') || afterCompLossCold.msgs.includes('enriched-roster-msg')
          || !afterCompLossCold.msgs.includes('live-12-new')) {
        faults.push(`Cold mount companion loss replay re-added pruned row: ${JSON.stringify(afterCompLossCold.msgs)}`);
      }
      if (!afterCompLossCold.drawerText.includes('No mail from this agent in this session.')) {
        faults.push(`Cold mount companion loss replay re-added drawer Last message: ${JSON.stringify(afterCompLossCold.drawerText)}`);
      }

      for (const d of diag.all()) faults.push(`retained-log diag: ${d}`);
    } finally {
      bridge.closeAllSse();
      await ctx.close();
    }

    // Phase 10 (#903 a10.1): Stale refresh clears Log and Last message while preserving train's signal ID history
    // across recovery even when the older ID is past the 30-row SSE replay tail; an independent new signal still
    // animates, and a true new visit still resets signal ID history.
    const srInit = await sync.call('prepare_stale_recovery');
    const { ctx: srCtx, page: srPage, diag: srDiag } = await openRealServerPage(browser, bridge, cfg.encodedSrWorker, {
      width: 1440, height: 900, clock: true,
    });
    try {
      await srPage.locator('[data-am-drawer][data-agent-id="builder:ctx_sr"]').waitFor({ timeout: 5000 });
      await srPage.waitForFunction(
        targetSeq => {
          const s = window.__ceSseStreams.at(-1);
          return s?.readyState === EventSource.OPEN && Number(s.lastEventId || 0) >= targetSeq;
        },
        srInit.initMsgSeq,
        { timeout: 5000 },
      );
      const srBeforeStale = await srPage.evaluate(() => ({
        msgs: [...document.querySelectorAll('.am-log-row .lm')].map(el => el.textContent || ''),
        lastMsg: document.querySelector('[data-am-drawer] .oh-out')?.textContent || '',
      }));
      if (!srBeforeStale.msgs.includes('sr-before-stale') || !srBeforeStale.lastMsg.includes('sr-before-stale')) {
        faults.push(`Phase 10 before stale expected sr-before-stale in Log and drawer, got ${JSON.stringify(srBeforeStale)}`);
      }

      // Stale refresh: clears Session Log and drawer Last message and closes SSE, without clearing seenSignalIds.
      await sync.call('set_stale_snapshot');
      const staleResp = srPage.waitForResponse(
        r => new URL(r.url()).pathname === '/api/om' && new URL(r.url()).searchParams.get('view') === 'agents' && r.ok(),
        { timeout: 10000 },
      );
      await srPage.clock.fastForward(30_000);
      await staleResp;
      await srPage.waitForFunction(
        () => /stale/i.test(document.querySelector('.utb-status')?.textContent || '')
          && document.querySelectorAll('.am-log-row').length === 0,
        null,
        { timeout: 5000 },
      );
      const srWhileStale = await srPage.evaluate(() => ({
        msgs: [...document.querySelectorAll('.am-log-row .lm')].map(el => el.textContent || ''),
        drawerText: document.querySelector('[data-am-drawer]')?.textContent || '',
        sseClosed: window.__ceSseStreams.every(s => s.readyState === EventSource.CLOSED),
      }));
      if (srWhileStale.msgs.length !== 0 || !srWhileStale.drawerText.includes('No mail from this agent in this session.')
          || !srWhileStale.sseClosed) {
        faults.push(`Phase 10 stale refresh must clear Log, Last message, and SSE: ${JSON.stringify(srWhileStale)}`);
      }

      // Push older dispatch:ctx_sr past the 30-row SSE replay tail, recover to fresh snapshot, and instrument live signals.
      const srRec = await sync.call('push_sr_past_tail_and_recover');
      await srPage.evaluate(() => {
        const am = document.querySelector('.am3')?._am;
        window.__ceSrHits = 0;
        if (am) {
          const origSignal = am.signal.bind(am);
          const origPill = am.pill.bind(am);
          am.signal = (...args) => { window.__ceSrHits++; return origSignal(...args); };
          am.pill = (...args) => { window.__ceSrHits++; return origPill(...args); };
        }
      });
      const recoverResp = srPage.waitForResponse(
        r => new URL(r.url()).pathname === '/api/om' && new URL(r.url()).searchParams.get('view') === 'agents' && r.ok(),
        { timeout: 10000 },
      );
      await srPage.clock.fastForward(30_000);
      await recoverResp;
      await srPage.waitForFunction(
        targetSeq => {
          const s = window.__ceSseStreams.at(-1);
          return s?.readyState === EventSource.OPEN && Number(s.lastEventId || 0) >= targetSeq;
        },
        srRec.lastPadSeq,
        { timeout: 5000 },
      );

      // Re-emit older dispatch:ctx_sr with a fresh seq after recovery: must NOT animate a duplicate signal.
      const srDup1 = await sync.call('reenter_sr_worker_top50');
      await srPage.waitForFunction(
        targetSeq => Number(window.__ceSseStreams.at(-1)?.lastEventId || 0) >= targetSeq,
        srDup1.dupSeq,
        { timeout: 5000 },
      );
      const afterSrDup = await srPage.evaluate(() => ({ hits: window.__ceSrHits }));
      if (afterSrDup.hits !== 0) {
        faults.push(`Phase 10 repeated older ID after stale refresh/recovery must fire 0 signals, got ${afterSrDup.hits}`);
      }

      // Independent new signal after recovery must still animate once and update Log + drawer Last message.
      const srNew = await sync.call('append_sr_new_signal');
      await srPage.waitForFunction(
        targetSeq => Number(window.__ceSseStreams.at(-1)?.lastEventId || 0) >= targetSeq,
        srNew.newSeq,
        { timeout: 5000 },
      );
      const afterSrNew = await srPage.evaluate(() => ({
        hits: window.__ceSrHits,
        msgs: [...document.querySelectorAll('.am-log-row .lm')].map(el => el.textContent || ''),
        lastMsg: document.querySelector('[data-am-drawer] .oh-out')?.textContent || '',
      }));
      if (afterSrNew.hits !== 1) {
        faults.push(`Phase 10 independent new signal after recovery must fire 1 signal, got ${afterSrNew.hits}`);
      }
      if (!afterSrNew.msgs.includes('sr-independent-new') || !afterSrNew.lastMsg.includes('sr-independent-new')) {
        faults.push(`Phase 10 independent new signal missing from Log/drawer: ${JSON.stringify(afterSrNew)}`);
      }

      // True new visit still resets signal ID history: push dispatch:ctx_sr past replay tail, navigate fresh,
      // and confirm a live dispatch:ctx_sr animates once on the new visit.
      const srRec2 = await sync.call('push_sr_past_tail_and_recover');
      await srPage.goto(bridge.baseUrl + cfg.encodedSrWorker, { waitUntil: 'domcontentloaded' });
      await srPage.locator('[data-am-drawer][data-agent-id="builder:ctx_sr"]').waitFor({ timeout: 5000 });
      await srPage.waitForFunction(
        targetSeq => {
          const s = window.__ceSseStreams.at(-1);
          return s?.readyState === EventSource.OPEN && Number(s.lastEventId || 0) >= targetSeq;
        },
        srRec2.lastPadSeq,
        { timeout: 5000 },
      );
      await srPage.evaluate(() => {
        const am = document.querySelector('.am3')?._am;
        window.__ceSrVisit2Hits = 0;
        if (am) {
          const origSignal = am.signal.bind(am);
          const origPill = am.pill.bind(am);
          am.signal = (...args) => { window.__ceSrVisit2Hits++; return origSignal(...args); };
          am.pill = (...args) => { window.__ceSrVisit2Hits++; return origPill(...args); };
        }
      });
      const srDup2 = await sync.call('reenter_sr_worker_top50');
      await srPage.waitForFunction(
        targetSeq => Number(window.__ceSseStreams.at(-1)?.lastEventId || 0) >= targetSeq,
        srDup2.dupSeq,
        { timeout: 5000 },
      );
      const afterSrVisit2 = await srPage.evaluate(() => ({ hits: window.__ceSrVisit2Hits }));
      if (afterSrVisit2.hits !== 1) {
        faults.push(`Phase 10 true new visit must reset signal ID history and animate 1 signal, got ${afterSrVisit2.hits}`);
      }

      for (const d of srDiag.all()) faults.push(`retained-log stale-recovery diag: ${d}`);
    } finally {
      bridge.closeAllSse();
      await srCtx.close();
    }
  } finally {
    sync.close();
    await browser.close();
    await bridge.close();
  }
  console.log(JSON.stringify({ subcommand: 'retained-log', faults }));
  if (faults.length) process.exit(1);
}

// #963 (c2): Coordinator row labels must never duplicate '#N' across old
// ('#660', 'Issue #662') and #952 ('#950 Telegram routing without a model') names,
// while preserving non-prefixed names ('#750 Orca update'), word boundaries
// ('#95' vs '#950'), and drawer issue links on a 30+ coordinator fixture.
async function cmdIssueLabels() {
  const bundle = loadServerBundle();
  const makeCoord = (id, opts) => ({
    node: id,
    role: 'coordinator',
    project: opts.project || 'os',
    parent: opts.parent || 'lead:os',
    prov: 'antigravity',
    agent: 'antigravity',
    model: 'gemini-4-neon',
    effort: 'med',
    pool: 'agy-gemini',
    st: 'working',
    status: 'working',
    state_since: '2026-12-03T15:10:00+08:00',
    issue: opts.issue || '',
    ...(opts.title !== undefined ? { title: opts.title } : {}),
    ...(opts.agent_title !== undefined ? { agent_title: opts.agent_title } : {}),
    ...(opts.tab_title !== undefined ? { tab_title: opts.tab_title } : {}),
    ...(opts.where !== undefined ? { where: opts.where } : {}),
  });
  const namedCases = [
    { id: 'coord-660', issue: '#660', title: '#660', want: '#660' },
    { id: 'coord-661', issue: '#661', tab_title: 'Coordinator · #661', where: 'os · #661', want: '#661' },
    { id: 'coord-662', issue: '#662', title: 'Issue #662', want: 'Issue #662' },
    { id: 'coord-663', issue: '#663', agent_title: 'Issue #663', want: 'Issue #663' },
    { id: 'coord-950', issue: '#950', title: '#950 Telegram routing without a model', want: '#950 Telegram routing without a model' },
    { id: 'coord-944', issue: '#944', agent_title: "#944 Agent Desk can't find pod", want: "#944 Agent Desk can't find pod" },
    { id: 'coord-793', issue: '#793', title: '#793 phone page', want: '#793 phone page' },
    { id: 'coord-664', issue: '#664', title: '#664 · Map fix', want: '#664 · Map fix' },
    { id: 'coord-665', issue: '#665', title: '#665: Check detail', want: '#665: Check detail' },
    { id: 'coord-750', issue: '#750', title: 'Orca update', want: '#750 Orca update' },
    { id: 'coord-95', issue: '#95', title: '#950 follow-up', want: '#95 #950 follow-up' },
  ];
  const devCoords = namedCases.map(c => makeCoord(c.id, c));
  for (let i = devCoords.length; i < 32; i++) {
    const num = 900 + i;
    devCoords.push(makeCoord(`coord-extra-${num}`, {
      issue: `#${num}`,
      title: i % 2 === 0 ? `#${num}` : `#${num} Task ${i}`,
    }));
  }
  const podCoords = [
    makeCoord('coord-pod-1', { project: 'pod', parent: 'lead:pod', issue: '#101', title: '#101 Gate check' }),
    makeCoord('coord-pod-2', { project: 'pod', parent: 'lead:pod', issue: '#102', title: 'Review cap' }),
  ];
  const rows = [
    {
      node: 'director', role: 'director', title: 'Director', project: '', parent: '',
      prov: 'claude', agent: 'claude', model: 'opus-5-5', effort: 'med', pool: 'claude-max',
      st: 'working', status: 'working', state_since: '2026-12-03T15:00:00+08:00',
    },
    {
      node: 'analyst-1', role: 'analyst', title: 'Release review', project: '', parent: 'director',
      prov: 'claude', agent: 'claude', model: 'opus-5-5', effort: 'high', pool: 'claude-max',
      st: 'idle', status: 'idle', state_since: '2026-12-03T15:05:00+08:00',
    },
    {
      node: 'scout-1', role: 'scout', title: 'Repo scan', project: '', parent: 'director',
      prov: 'antigravity', agent: 'antigravity', model: 'sonnet-5', effort: 'high', pool: 'agy-claude',
      st: 'working', status: 'working', state_since: '2026-12-03T15:06:00+08:00',
    },
    {
      node: 'lead:os', role: 'lead', title: 'os', project: 'os', parent: 'director',
      prov: 'claude', agent: 'claude', model: 'opus-5-5', effort: 'med', pool: 'claude-max',
      st: 'working', status: 'working', state_since: '2026-12-03T15:01:00+08:00', ln: 0,
    },
    {
      node: 'lead:pod', role: 'lead', title: 'pod', project: 'pod', parent: 'director',
      prov: 'claude', agent: 'claude', model: 'opus-5-5', effort: 'med', pool: 'claude-max',
      st: 'working', status: 'working', state_since: '2026-12-03T15:02:00+08:00', ln: 1,
    },
    {
      node: 'lead:demo-app', role: 'lead', title: 'demo-app', project: 'demo-app', parent: 'director',
      prov: 'claude', agent: 'claude', model: 'sonnet-5', effort: 'med', pool: 'claude-max',
      st: 'idle', status: 'idle', state_since: '2026-12-03T15:03:00+08:00', ln: 2,
    },
    ...devCoords,
    ...podCoords,
  ];
  const totalCoords = devCoords.length + podCoords.length;
  const tab = {
    agents: rows,
    work: [],
    issue_names: {},
    log: [],
    build: { snapshot_at: FIXTURE_CLOCK.iso, stale: false },
  };
  const srv = await startProofServer(bundle, tab);
  const { chromium } = loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable(), headless: true });
  const faults = [];
  const dupIssueRe = /#([1-9][0-9]*)\s+(?:issue\s+)?#\1(?![0-9])/i;
  const measure = page => page.evaluate(() => {
    const root = document.querySelector('.am3');
    const coords = [...root.querySelectorAll('.am3-n.r-coord')].filter(el => {
      const r = el.getBoundingClientRect();
      return r.width > 0 && r.height > 0 && getComputedStyle(el).visibility === 'visible';
    });
    const labels = Object.fromEntries(coords.map(el => [
      el.dataset.id,
      (el.querySelector('.ct')?.textContent || '').replace(/\s+/g, ' ').trim(),
    ]));
    return {
      visibleCoords: coords.length,
      totalCoords: [...root._am.M.byId.values()].filter(node => node.role === 'coordinator' && !node.more).length,
      overflow: document.documentElement.scrollWidth - window.innerWidth,
      labels,
    };
  });
  try {
    for (const [width, height] of [[1920, 1080], [1440, 900], [2560, 1440]]) {
      const tag = `${width}x${height}`;
      const { ctx, page, diag } = await openServedPage(browser, srv.baseUrl, '/agents', { width, height, touch: false });
      try {
        const auto = await measure(page);
        if (auto.totalCoords !== totalCoords) {
          faults.push(`${tag}: expected ${totalCoords} coordinators in the Auto model, got ${auto.totalCoords}`);
        }
        // The v3.2.14 More mode exposes the rows folded in Auto.
        await page.locator('[data-am-detail="2"]').click();
        const more = await measure(page);
        if (more.visibleCoords < auto.visibleCoords) {
          faults.push(`${tag}: More displays fewer coordinators than Auto`);
        }
        let unfolded = more;
        for (let i = 0; i < totalCoords && unfolded.visibleCoords < totalCoords; i++) {
          const fold = page.locator('.am3-n[data-fold="closed"]').first();
          if (!(await fold.count())) break;
          await fold.click();
          unfolded = await measure(page);
        }
        if (unfolded.visibleCoords !== totalCoords || unfolded.overflow > 1) {
          faults.push(`${tag}: expected all ${totalCoords} coordinators after unfolding without overflow; got ${unfolded.visibleCoords}, overflow ${unfolded.overflow}px`);
        }
        if (auto.overflow > 1) {
          faults.push(`${tag}: horizontal overflow ${auto.overflow}px`);
        }
        for (const [id, text] of Object.entries(unfolded.labels)) {
          if (dupIssueRe.test(text)) faults.push(`${tag} ${id}: duplicated issue number "${text}"`);
        }
        for (const c of namedCases) {
          const got = unfolded.labels[c.id];
          if (got !== c.want) faults.push(`${tag} ${c.id}: label "${got}" != "${c.want}"`);
        }

        if (width === 1440) {
          for (const [id, num, want] of [
            ['coord-660', '660', 'Open #660 in Work'],
            ['coord-662', '662', 'Open #662 in Work'],
            ['coord-950', '950', 'Open #950 (Telegram routing without a model) in Work'],
            ['coord-750', '750', 'Open #750 (Orca update) in Work'],
          ]) {
            await page.locator(`.am3-n[data-id="${id}"]`).click();
            await page.locator(`[data-am-drawer][data-agent-id="${id}"]`).waitFor({ timeout: 5000 });
            const linkText = await page.locator(`[data-am-drawer] a[href*="%23${num}"]`).textContent();
            if ((linkText || '').trim() !== want) {
              faults.push(`${tag} drawer ${id} issue link "${linkText}" != "${want}"`);
            }
          }
          await page.locator('[data-am-close]').click();
        }

        for (const d of diag.all()) faults.push(`${tag} diag: ${d}`);
      } finally {
        await ctx.close();
      }
    }
  } finally {
    await browser.close();
    await srv.close();
  }
  console.log(JSON.stringify({ subcommand: 'issue-labels', totalCoords, faults }));
  if (faults.length) process.exit(1);
}

async function cmdStableTree() {
  const fixture = JSON.parse(process.env.CE_AGENTS_TAB);
  const srv = await startProofServer(loadServerBundle(), fixture, {
    work: [{ id: 'os#1061', stage: 'working', item: 'Agents map' }],
  });
  const { chromium } = loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable(), headless: true });
  const faults = [];
  const stable = fixture.agents.map(row => row.role === 'director' ? 'director' : row.node).sort();
  const partialTab = {
    ...fixture,
    agents: fixture.agents.filter(row => row.source !== 'resident roster'
      && row.role !== 'analyst' && row.role !== 'reviewer'),
    build: { ...fixture.build, roster_at: null, roster_unavailable: true },
  };
  try {
    for (const [width, height] of [[411, 793], [1440, 900]]) {
      srv.state.tab = partialTab;
      let releaseAgents;
      srv.state.agentsGate = new Promise(resolve => { releaseAgents = resolve; });
      const assertColdLoad = async (page, phase) => {
        const workingLabel = await page.locator('.utb-ctl-main').getAttribute('aria-label');
        if (await page.locator('.am3-n, [data-focus-id="tab-agents"] .cnt').count()
            || workingLabel?.includes('working')) {
          faults.push(`${width} rendered an Agents tree or count ${phase}`);
        }
      };
      const { ctx, page, diag } = await openServedPage(browser, srv.baseUrl, '/agents', {
        width, height, touch: width === 411, clock: true,
        readySelector: '[data-am-error]',
        beforeReady: async page => {
          try {
            await page.locator('[data-focus-id="tab-work"] .cnt').waitFor();
            await assertColdLoad(page, 'before the Agents response');
          } finally {
            releaseAgents();
            srv.state.agentsGate = null;
          }
        },
      });
      try {
        const cards = page.locator('.am3-n');
        await assertColdLoad(page, 'after the unavailable Agents response');
        srv.state.tab = fixture;
        await page.clock.fastForward(30_000);
        await cards.first().waitFor();
        for (const mode of ['auto', '0', '2']) {
          await page.locator(`[data-am-detail="${mode}"]`).click();
          const result = await page.evaluate(() => {
            const cards = [...document.querySelectorAll('.am3-n')];
            const card = id => cards.find(el => el.dataset.id === id);
            const lead = card('role:os/lead');
            return {
              ids: cards.map(el => el.dataset.id).sort(),
              total: document.querySelector('[data-am-sum] b').textContent,
              legend: [...document.querySelectorAll('[data-am-model] b')]
                .reduce((sum, el) => sum + Number(el.textContent), 0),
              missingDetails: cards.filter(el => !el.querySelector('.ct, .hn')?.textContent
                || !el.querySelector('.rt')?.textContent.trim()
                || !el.querySelector('.stw')?.textContent.trim()).map(el => el.dataset.id),
              clippedModels: cards.filter(el => {
                const route = el.querySelector('.rt');
                return route && route.getBoundingClientRect().right > route.parentElement.getBoundingClientRect().right + 1;
              }).map(el => el.dataset.id),
              lead: lead.textContent,
              leadCards: cards.filter(el => {
                for (let ancestor = el; ancestor; ancestor = card(ancestor.dataset.parent)) {
                  if (ancestor === lead) return true;
                }
                return false;
              }).length,
              coordinator: card('orca:fixture:991').textContent,
              designerParent: card('orca-folder:ws-4:tab:designer').dataset.parent,
              gate: card('orca:fixture:1050').querySelector('.stw').textContent,
              review: card('orca:fixture:1048').querySelector('.stw').textContent,
              owner: card('orca:fixture:763').querySelector('.stw').textContent,
              overflow: document.documentElement.scrollWidth - innerWidth,
            };
          });
          const tag = `${width} ${mode}`;
          if (JSON.stringify(result.ids) !== JSON.stringify(stable)) faults.push(`${tag} membership: ${result.ids}`);
          if (result.total !== `${stable.length} cards` || result.legend !== stable.length) {
            faults.push(`${tag} counts: ${result.total}, ${result.legend} in legend`);
          }
          if (result.missingDetails.length || result.clippedModels.length || result.overflow > 1) {
            faults.push(`${tag} details: ${result.missingDetails}; clipped: ${result.clippedModels}; overflow: ${result.overflow}`);
          }
          if (!result.lead.includes(`${result.leadCards} cards`) || !result.lead.includes('working')
              || !result.coordinator.includes('Recover coordinator route')
              || result.designerParent !== 'orca-folder:ws-4:tab:leaf'
              || result.gate !== 'waiting: gate' || result.review !== 'waiting: review' || result.owner !== 'waiting: j3w1 card') {
            faults.push(`${tag} card text or parent: ${JSON.stringify(result)}`);
          }
          if (mode === 'auto' && process.env.CE_AGENTS_SCREENSHOTS) {
            await page.screenshot({ path: join(process.env.CE_AGENTS_SCREENSHOTS, `agents-map-${width}.png`),
              fullPage: true, animations: 'disabled' });
          }
        }
        srv.state.tab = { ...partialTab, build: { ...partialTab.build, board_at: fixture.build.board_at + 30 } };
        await Promise.all([
          page.waitForResponse(res => res.url().endsWith('/api/om?view=agents')),
          page.clock.fastForward(30_000),
        ]);
        await page.waitForFunction(() => document.body.textContent.includes('· stale'));
        if (await cards.count() !== stable.length) faults.push(`${width} accepted a new board without its roster`);
        srv.state.tab = {
          ...fixture,
          agents: fixture.agents.filter(row => row.node !== 'orca:fixture:review-970'),
          build: { ...fixture.build, roster_at: fixture.build.roster_at + 60 },
        };
        await page.clock.fastForward(30_000);
        await page.locator('[data-id="orca:fixture:review-970"]').waitFor({ state: 'detached' });
        if (await cards.count() !== stable.length - 1) faults.push(`${width} rejected a newer snapshot`);
        srv.state.tab = fixture;
        for (const fault of diag.all()) faults.push(`${width} ${fault}`);
      } finally {
        await ctx.close();
      }
    }
  } finally {
    await browser.close();
    await srv.close();
  }
  console.log(JSON.stringify({ subcommand: 'stable-tree', faults }));
  if (faults.length) process.exit(1);
}

const sub = process.argv[2] || 'sweep';
if (sub === 'sweep') await cmdSweep();
else if (sub === 'maps') await cmdMaps();
else if (sub === 'states') await cmdAgentStates();
else if (sub === 'models') await cmdModels();
else if (sub === 'issue-labels') await cmdIssueLabels();
else if (sub === 'stable-tree') await cmdStableTree();
else if (sub === 'real-live') await cmdRealLive();
else if (sub === 'restart-expiry') await cmdRestartExpiry();
else if (sub === 'retained-log') await cmdRetainedLog();
else throw new Error('unknown subcommand: ' + sub);
