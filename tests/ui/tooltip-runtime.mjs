// Offline Chromium interaction proof for the shared Workboard tooltip runtime (#852).
// Exercises real server-assembled template pages and source fixtures across desktop, compact/touch, and zoomed viewports:
//   1. Dashboard (/): bar chart mouse hover (300 ms delay, placement & viewport clamping, aria-describedby attach/restore,
//      Escape/scroll/blur/leave dismissal) + verified keyboard/AT-accessible .chart-tbl data table parity.
//   2. Releases (/releases): stacked bar chart reading on hover + .chart-tbl data table parity.
//   3. Steps (/steps): .tl-seg hover reading + keyboard focus on .sk-bar revealing full per-stage timeline reading.
//      (Uses mocked build.stuck timeline fixtures; live Workboard backend build.stuck producer gap already exists.)
//   4. Agents (/agents): node keyboard focus (preserving aria-label), real refresh callback updating reused focused
//      Analyst node's data-tip live + node removal hiding #tip, multi-root boot/park cleanup,
//      2x zoomed 411 px visual-viewport wrapping & offset-aware clamping, silent/fallback/health marks, D92 drawer
//      suppression, chip-tier route hover, and platform mark (.pmk) hover.
//   5. Shared .to-ic control on the Previews template: D92 suppression at >= 600 px vs icon-only at < 600 px,
//      trusted Chromium CDP touch & pen presses (wide 575 ms activates with no silent hold; compact 575 ms shows #tip, suppresses click, hides after
//      1.5 s / next touch), Escape/resize invalidation at 180 ms before 500 ms kit timer + subsequent valid hold,
//      real pinned v3.2.6.1 om-ui.js (from fb0aef1 when present) no-data-tip .to-ic hold/activation checks, and strict
//      non-takeover + XSS/oversized/blank validation.
//   6. Template Browser (/browser) at 1440, 750, and 411 px: single #tip renderer (no #bar-tip), zero duplicate native
//      title on #takeover/#zoom-chip/#control-more/#passwords-open/#more-toggle/#agent-activity/#agent-waiting and
//      quick-fill drawer controls (.panel-totp, User, Pass), #849 dynamic compact More vs wide suppression, wide
//      #passwords-open long touch/pen activation, compact #more-toggle & #control-more trusted hold click suppression,
//      and pending sign-in waits dynamic data-tip.
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { createServer } from 'node:http';
import { extname, join, resolve } from 'node:path';
import {
  FIXTURE_CLOCK, FIXTURES_DIR, REPO_ROOT, STATIC_DIR,
  attachPageDiagnostics, chromiumExecutable, createGuardedContext, fixtureGateStatus,
  frozenClockScript, isRegularFile, loadPlaywright, waitForPageReady,
} from './harness.mjs';

const MIME = {
  '.css': 'text/css; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.svg': 'image/svg+xml; charset=utf-8',
  '.woff2': 'font/woff2',
  '.png': 'image/png',
};
const NOVNC_DIR = resolve(REPO_ROOT, 'kit/browser/ui/vendor/novnc');
const V3261_COMMIT = 'fb0aef1';
const TOOLTIP_REFRESH = 'button.btn.to-ic[data-tooltip-refresh]';

function loadV3261CeUi() {
  try {
    return execFileSync('git', ['show', `${V3261_COMMIT}:kit/browser/ui/static/om-ui.js`], {
      cwd: REPO_ROOT, encoding: 'utf8', maxBuffer: 4 * 1024 * 1024, stdio: ['ignore', 'pipe', 'ignore'],
    });
  } catch {
    return null;
  }
}

function renderPages() {
  const py = [
    'import json, sys',
    'sys.path.insert(0, "kit/lib")',
    'from om_browser_ui import server, web',
    'assets = server.Assets()',
    'routes = {"/": server.DASHBOARD_PAGE, "/releases": server.RELEASES_PAGE, "/steps": server.STEPS_PAGE, "/steps/fixture": server.STEP_DETAIL_PAGE, "/agents": server.AGENTS_PAGE, "/agents/director": server.AGENTS_PAGE, "/usage": server.USAGE_PAGE, "/previews": server.PREVIEWS_PAGE, "/previews/example-pr41": server.PREVIEWS_PAGE, "/browser": server.BROWSER_PAGE, **server.SYSTEM_ROUTES}',
    'csp = dict(web.security_headers({"origin": ""}))["Content-Security-Policy"]',
    'out = {r: assets.page(p, "test-csrf-token", "j3w1@example.com", path=r).decode("utf-8") for r, p in routes.items()}',
    'print(json.dumps({"prefix": assets.prefix, "csp": csp, "pages": out}))',
  ].join('\n');
  return JSON.parse(execFileSync('python3', ['-I', '-c', py], { cwd: REPO_ROOT, encoding: 'utf8', maxBuffer: 16 * 1024 * 1024 }));
}

function buildPayloads(fx) {
  const DAY = '2026-12-03';
  const fleet = structuredClone(fx.agents['17r']);
  const absentLead = (fx.agents['17h']?.leads || []).find(l => l.health === 'absent');
  const targetLead = absentLead && (fleet.leads || []).find(l => l.id === absentLead.id);
  if (targetLead) { targetLead.health = absentLead.health; targetLead.st = absentLead.st; }

  const agents = [];
  const walk = (n, parent = '', repo = '') => {
    const project = n.role === 'lead' ? n.title : repo;
    agents.push({
      node: n.id, role: n.role, title: n.title, project, parent,
      prov: n.prov || '', agent: n.prov || '', model: n.model || '', effort: n.effort || '',
      pool: n.pool || '', st: n.st, status: n.st, since: n.since || '', issue: n.issue || '',
      ln: n.ln, job: n.job === true,
      ...(n.health === 'absent' ? { seat_absence: { absent: true, recorded_state: 'running', observed_at: `${DAY}T16:15:00+08:00`, fresh_until: `${DAY}T16:25:00+08:00` } } : {}),
      ...(n.fb ? { fb: n.fb, req: n.req } : {}),
      ...(n.silent ? { silent: n.silent, lastOut: n.lastOut } : {}),
    });
    for (const k of n.kids || []) walk(k, n.id, project);
  };
  walk(fleet.director);
  for (const g of [fleet.analysts, fleet.scouts, fleet.leads]) for (const n of g || []) walk(n, 'director');

  const todayStart = Date.parse(`${DAY}T00:00:00+08:00`);
  const fmtDay = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit' });
  const shippedDays = fx.dashboard.shipped14.map((entry, idx) => ({
    date: fmtDay.format(new Date(todayStart - (fx.dashboard.shipped14.length - 1 - idx) * 86_400_000 + 12 * 3600_000)),
    dev: entry[2],
    train: entry[2] === null ? null : 0,
  }));
  const releaseRows = fx.releases.rows.map(r => ({
    id: `${r.project}:${r.v}`,
    product: r.project === 'os' ? 'OS' : r.project,
    project: r.project, version: r.v, summary: r.title, issue: r.issue || '', date: DAY,
    publication: r.where?.word === 'earlier' ? 'published' : 'prepared',
    at: `${DAY}T${r.when.slice(-5)}:00+08:00`,
  }));
  const nowSec = FIXTURE_CLOCK.epochMs / 1000;
  const board = {
    work: [], releases: releaseRows, agents, steps: [],
    build: [{
      release_history: { current: { dev: { state: 'verified', version: '5.0.145', installed_at: `${DAY}T15:52:00+08:00` }, edge: { state: 'verified', version: '5.0.143', installed_at: `${DAY}T14:20:00+08:00` } } },
      needs_you: { coverage: 'complete', omitted_cards: 0, cards: [], telegram_url: 'https://t.me/CeFixtureBot' },
      release_rows: releaseRows, release_rows_omitted: 0, shipped_14d: shippedDays,
      stuck: fx.stuck.tasks, usage: { claude_weekly_pct: 41 },
    }],
  };
  const control = {
    mode: 'agents',
    activity: { who: 'Scout', what: 'reading a page', since: nowSec - 1200 },
    waiting: [
      { place: 1, who: 'Builder', purpose: 'verifying the staging form', since: nowSec - 300 },
    ],
    requests: [],
    desktop: { connected: true, width: 1280, height: 800, since: nowSec - 1200 },
  };
  const quickAccounts = [{
    id: 'acc_gh',
    label: 'github.com · j3w1',
    path: 'github.com/j3w1',
    username: 'j3w1',
    default: true,
    default_confirmed: true,
    totp: { has_seed: true },
    sites: ['github.com'],
  }];
  const jsonRoutes = {
    '/api/previews': {
      ok: true, status: 'ok', available: true, observed_at: FIXTURE_CLOCK.iso,
      count: 1, running_count: 1, expired_count: 0,
      failed: [], failed_count: 0, truncated: false, omitted: 0,
      items: [{ ...fx.previews.items[1], expired: false }],
    },
    '/api/status': { ok: true, status: { control }, owner_has_control: false,
      stop_control: { available: true, stopped: false } },
    '/api/control/status': { ok: true, status: { control }, owner_has_control: false },
    '/api/auth/waits': { ok: true, waits: [] },
    '/api/pm/tree': { ok: true, tree: { accounts: quickAccounts, proposals: [], fetched_at: FIXTURE_CLOCK.iso, source: { generation: 1 } } },
    '/api/pm/code': { ok: true, code: '482175', remaining: 25 },
    '/api/pm/offers': { ok: true, offers: [] },
    '/api/pm/cert/tabs': { ok: true, tabs: [] },
    '/api/pm/cert/list': { ok: true, records: [] },
    '/api/pm/pending': { ok: true, proposals: 0 },
    '/api/fill/tabs': { ok: true, tabs: [{ tab: 'T1', origin: 'https://github.com', title: 'GitHub', active: true }] },
  };
  return { board, control, jsonRoutes };
}

async function startFixtureServer() {
  assert.equal(fixtureGateStatus(process.env).allowed, true, 'OM_UI_V3_FIXTURE_MODE must be set to a trusted mode');
  const bundle = renderPages();
  const fx = JSON.parse(readFileSync(join(FIXTURES_DIR, 'fixtures.json'), 'utf8'));
  const { board, control, jsonRoutes } = buildPayloads(fx);
  const v3261CeUi = loadV3261CeUi();
  let currentAgents = structuredClone(board.agents);
  let currentWaits = [];
  let tabBoard = board;
  const send = (res, status, type, body, extra = {}) => {
    res.writeHead(status, { 'Content-Type': type, 'Cache-Control': 'no-store', ...extra });
    res.end(body);
  };
  const serveStatic = (base, rel, res) => {
    const file = resolve(base, rel);
    if (!file.startsWith(base + '/') || !isRegularFile(file)) return false;
    send(res, 200, MIME[extname(file)] || 'application/octet-stream', readFileSync(file));
    return true;
  };
  const server = createServer((req, res) => {
    const url = new URL(req.url || '/', 'http://127.0.0.1');
    const p = url.pathname;
    if (p === '/v3261/om-ui.js' && v3261CeUi) {
      return send(res, 200, 'text/javascript; charset=utf-8', v3261CeUi);
    }
    if (p === '/v3261/previews' && v3261CeUi) {
      const html = bundle.pages['/previews'].replace(
        `${bundle.prefix}app/om-ui.js`,
        '/v3261/om-ui.js',
      );
      return send(res, 200, 'text/html; charset=utf-8', html, { 'Content-Security-Policy': bundle.csp });
    }
    if (Object.hasOwn(bundle.pages, p)) return send(res, 200, 'text/html; charset=utf-8', bundle.pages[p], { 'Content-Security-Policy': bundle.csp });
    if (p.startsWith(bundle.prefix + 'app/') && serveStatic(STATIC_DIR, p.slice(bundle.prefix.length + 4), res)) return;
    if (p.startsWith(bundle.prefix + 'novnc/') && serveStatic(NOVNC_DIR, p.slice(bundle.prefix.length + 6), res)) return;
    if (p === '/api/om') {
      const view = url.searchParams.get('view') || 'now';
      if (view === 'answers') return send(res, 200, 'application/json', JSON.stringify({ ok: true, coverage: 'complete', answers: [], omitted: 0 }));
      if (view === 'agents') return send(res, 200, 'application/json', JSON.stringify({ ok: true, tab: { agents: currentAgents, work: board.work, issue_names: fx.issueNames, log: fx.agentLog, build: { snapshot_at: FIXTURE_CLOCK.iso, stale: false } } }));
      if (view === 'usage') return send(res, 200, 'application/json', JSON.stringify({ ok: true, tab: { build: { usage: null } } }));
      return send(res, 200, 'application/json', JSON.stringify({ ok: true, snapshot: 'fresh', stale: false, as_of: FIXTURE_CLOCK.epochMs / 1000, snapshot_at: FIXTURE_CLOCK.epochMs / 1000, board: tabBoard }));
    }
    if (p === '/api/system') return send(res, 200, 'application/json', '{"ok":false}');
    if (p === '/api/om/comms/stream' || p === '/api/om/comms' || p === '/api/events') {
      res.writeHead(200, { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-store' });
      res.write(p === '/api/events' ? `data: ${JSON.stringify(control)}\n\n` : ': ok\n\n');
      return;
    }
    if (p === '/api/auth/waits') {
      return send(res, 200, 'application/json', JSON.stringify({ ok: true, waits: currentWaits }));
    }
    if (Object.hasOwn(jsonRoutes, p)) return send(res, 200, 'application/json', JSON.stringify(jsonRoutes[p]));
    send(res, 404, 'text/plain', 'not found\n');
  });
  await new Promise(r => server.listen(0, '127.0.0.1', r));
  return {
    server,
    origin: `http://127.0.0.1:${server.address().port}`,
    hasV3261: Boolean(v3261CeUi),
    setAgents(next) { currentAgents = structuredClone(next); },
    resetAgents() { currentAgents = structuredClone(board.agents); },
    baseAgents() { return structuredClone(board.agents); },
    setWaits(waits) { currentWaits = waits; },
    setTabBoard(next) { tabBoard = next; },
  };
}

// Minimal offline RFB WebSocket stub so /browser renders cleanly inside createGuardedContext (which blocks real sockets).
function offlineSockets() {
  class FixtureSocket extends EventTarget {
    static CONNECTING = 0; static OPEN = 1; static CLOSING = 2; static CLOSED = 3;
    readyState = 0; protocol = ''; binaryType = 'arraybuffer';
    onerror = null; onmessage = null; onopen = null; onclose = null; phase = 0;
    constructor(url) {
      super();
      this.path = new URL(url).pathname;
      setTimeout(() => {
        if (this.readyState !== 0) return;
        this.readyState = 1;
        this.emit('open', new Event('open'));
        if (this.path === '/ws/vnc') this.reply(new TextEncoder().encode('RFB 003.008\n'));
      }, 0);
    }
    emit(type, ev) { this['on' + type]?.(ev); this.dispatchEvent(ev); }
    reply(data) { setTimeout(() => this.emit('message', new MessageEvent('message', { data: data.buffer })), 0); }
    send() {
      if (this.path !== '/ws/vnc') return;
      if (this.phase === 0) this.reply(new Uint8Array([1, 1]));
      else if (this.phase === 1) this.reply(new Uint8Array(4));
      else if (this.phase === 2) {
        const label = new TextEncoder().encode('Fixture desktop');
        const init = new Uint8Array(24 + label.length);
        const view = new DataView(init.buffer);
        view.setUint16(0, 1280); view.setUint16(2, 800);
        init.set([32, 24, 0, 1, 0, 255, 0, 255, 0, 255, 16, 8], 4);
        view.setUint32(20, label.length); init.set(label, 24);
        this.reply(init);
      }
      this.phase++;
    }
    close() { this.readyState = 3; this.emit('close', new CloseEvent('close', { wasClean: true })); }
  }
  window.WebSocket = FixtureSocket;
}

async function withPage(browser, origin, path, [width, height], {
  touch = false, sockets = false, captureIntervals = false, label = path, progress,
} = {}, fn) {
  const violations = [];
  progress?.('create context');
  const context = await createGuardedContext(browser, origin, {
    viewport: { width, height }, colorScheme: 'dark', reducedMotion: 'reduce',
    hasTouch: touch, isMobile: touch, deviceScaleFactor: 1,
  }, { onViolation: v => violations.push(v) });
  try {
    progress?.('prepare page');
    const page = await context.newPage();
    const diagnostics = attachPageDiagnostics(page, { originViolations: violations });
    await context.addInitScript(frozenClockScript());
    if (sockets) await context.addInitScript(offlineSockets);
    if (captureIntervals) {
      await context.addInitScript(() => {
        const orig = window.setInterval;
        window.__refreshCallbacks = [];
        window.setInterval = function (fn, ms, ...args) {
          if (typeof fn === 'function' && ms >= 1000) window.__refreshCallbacks.push(() => fn(...args));
          return orig.call(this, fn, ms, ...args);
        };
      });
    }
    progress?.('navigate');
    await page.goto(origin + path);
    progress?.('wait for page readiness');
    await waitForPageReady(page);
    progress?.('check tabs');
    const out = await fn(page, context);
    assert.deepEqual(diagnostics.all(), [], `${label}: unexpected diagnostics`);
    return out;
  } finally {
    progress?.('close context');
    await context.close();
  }
}

async function mountTooltipRefresh(page) {
  // Previews refreshes automatically. Exercise the shared button on the same template outside its repaint boundary.
  await page.evaluate(() => {
    const { CEUI, CESite } = window;
    const action = CEUI.btnIc({ icon: 'refresh', label: 'Refresh', attrs: CEUI.raw('data-tooltip-refresh') });
    const toolbar = CEUI.toolbar({ label: 'Tooltip test controls', actions: CEUI.raw(action) });
    document.querySelector('.prev-page').after(CESite.nodes(toolbar));
  });
  const refresh = page.locator(TOOLTIP_REFRESH);
  await refresh.waitFor({ state: 'visible' });
  return refresh;
}

const tipState = page => page.evaluate(() => {
  const tips = [...document.querySelectorAll('.tip')];
  const tip = document.getElementById('tip');
  const r = tip ? tip.getBoundingClientRect() : null;
  const vv = window.visualViewport;
  return {
    count: tips.length,
    barTipCount: document.querySelectorAll('#bar-tip').length,
    visibleCount: tips.filter(t => !t.hidden).length,
    hidden: tip ? tip.hidden : true,
    role: tip?.getAttribute('role') || null,
    text: tip?.textContent || '',
    outsideRoot: tip ? !document.querySelector('[data-page-root]')?.contains(tip) : false,
    rect: r ? { left: r.left, top: r.top, right: r.right, bottom: r.bottom, width: r.width, height: r.height } : null,
    overflows: tip ? {
      x: tip.scrollWidth > tip.clientWidth + 1,
      y: tip.scrollHeight > tip.clientHeight + 1,
      scrollWidth: tip.scrollWidth,
      clientWidth: tip.clientWidth,
      scrollHeight: tip.scrollHeight,
      clientHeight: tip.clientHeight,
    } : null,
    vx: vv ? vv.offsetLeft : 0,
    vy: vv ? vv.offsetTop : 0,
    vw: vv?.width || document.documentElement.getBoundingClientRect().width,
    vh: vv?.height || window.innerHeight,
    scale: vv?.scale || 1,
  };
});

async function hoverTip(page, locator, waitMs = 360) {
  await locator.scrollIntoViewIfNeeded();
  await page.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))));
  await locator.hover();
  await page.waitForTimeout(waitMs);
  return tipState(page);
}

async function focusTip(page, locator, waitMs = 360) {
  await locator.focus();
  await page.waitForTimeout(waitMs);
  return tipState(page);
}

// Trusted Chromium CDP touch or pen press/hold (real isTrusted PointerEvent + click dispatch).
async function trustedPress(page, cdp, selector, {
  pointerType = 'touch', holdMs = 575, midMs = 220, onMid = null, waitRelease = false, dismissNextTouch = false,
} = {}) {
  const loc = page.locator(selector).first();
  await loc.scrollIntoViewIfNeeded();
  await page.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))));
  const box = await loc.boundingBox();
  assert.ok(box && box.width > 0 && box.height > 0, `target not measurable: ${selector}`);
  const x = Math.round(box.x + box.width / 2);
  const y = Math.round(box.y + box.height / 2);

  await page.evaluate(sel => {
    const el = document.querySelector(sel);
    window.__tipProbe = { clicks: 0, trustedDown: false, downType: '', tipHoldCount: 0 };
    const onDown = e => { window.__tipProbe.trustedDown = e.isTrusted; window.__tipProbe.downType = e.pointerType; };
    const onClick = e => { if (e.isTrusted) window.__tipProbe.clicks += 1; };
    const onHold = () => { window.__tipProbe.tipHoldCount += 1; };
    el.addEventListener('pointerdown', onDown, true);
    el.addEventListener('click', onClick);
    el.addEventListener('tip-hold', onHold);
    window.__tipProbeCleanup = () => {
      el.removeEventListener('pointerdown', onDown, true);
      el.removeEventListener('click', onClick);
      el.removeEventListener('tip-hold', onHold);
    };
  }, selector);

  try {
    if (pointerType === 'touch') {
      await cdp.send('Input.dispatchTouchEvent', {
        type: 'touchStart',
        touchPoints: [{ x, y, radiusX: 4, radiusY: 4, force: 1, id: 1 }],
      });
    } else {
      await cdp.send('Input.dispatchMouseEvent', { type: 'mouseMoved', x, y, pointerType: 'pen' });
      await cdp.send('Input.dispatchMouseEvent', { type: 'mousePressed', x, y, button: 'left', buttons: 1, clickCount: 1, pointerType: 'pen' });
    }
    await page.waitForTimeout(midMs);
    const midHidden = (await tipState(page)).hidden;
    if (onMid) await onMid({ x, y });
    await page.waitForTimeout(Math.max(0, holdMs - midMs));
    const held = await tipState(page);
    if (pointerType === 'touch') {
      await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
    } else {
      await cdp.send('Input.dispatchMouseEvent', { type: 'mouseReleased', x, y, button: 'left', buttons: 0, clickCount: 1, pointerType: 'pen' });
    }
    await page.waitForTimeout(80);
    const afterUpHidden = (await tipState(page)).hidden;
    let dismissedByNextTouch = null;
    if (dismissNextTouch) {
      await cdp.send('Input.dispatchTouchEvent', {
        type: 'touchStart',
        touchPoints: [{ x: 2, y: 2, radiusX: 4, radiusY: 4, force: 1, id: 2 }],
      });
      await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
      await page.waitForTimeout(40);
      dismissedByNextTouch = (await tipState(page)).hidden;
    }
    let afterReleaseHidden = null;
    if (waitRelease) {
      await page.waitForTimeout(1600);
      afterReleaseHidden = (await tipState(page)).hidden;
    }
    const probe = await page.evaluate(() => window.__tipProbe);
    return { ...probe, midHidden, held, afterUpHidden, dismissedByNextTouch, afterReleaseHidden };
  } finally {
    await page.evaluate(() => { window.__tipProbeCleanup?.(); delete window.__tipProbeCleanup; delete window.__tipProbe; });
  }
}

// Verifies the chart's folded <table class="chart-tbl"> exposes the same one-series value as the bar's data-tip.
async function readChartTableColumn(page, chartScope, colIndex) {
  const summary = page.locator(`${chartScope} details.ship-nums > summary`);
  const wasOpen = await page.locator(`${chartScope} details.ship-nums`).evaluate(el => Boolean(el?.open));
  if (!wasOpen) await summary.click();
  try {
    return await page.evaluate(({ chartScope, colIndex }) => {
      const tbl = document.querySelector(`${chartScope} table.chart-tbl`);
      if (!tbl || !tbl.getClientRects().length) return null;
      const heads = [...tbl.querySelectorAll('thead th')].map(th => th.textContent.trim());
      const rows = Object.fromEntries([...tbl.querySelectorAll('tbody tr')].map(tr => [
        tr.querySelector('th')?.textContent.trim() || '',
        [...tr.querySelectorAll('td')].map(td => td.textContent.trim()),
      ]));
      const idx = colIndex < 0 ? heads.length - 1 + colIndex : colIndex;
      return {
        caption: tbl.querySelector('caption')?.textContent.trim() || '',
        colLabel: heads[idx + 1] || '',
        shipped: rows.shipped?.[idx] ?? null,
      };
    }, { chartScope, colIndex });
  } finally {
    if (!wasOpen) await summary.click();
  }
}

async function proveWorkTabs(browser, srv) {
  const tabs = [
    ['Dashboard', '/', '1'], ['Agents', '/agents', '0'], ['Releases', '/releases', '1'],
    ['Steps', '/steps', '1'], ['Usage', '/usage', '63%'], ['System', '/system', '0'],
    ['Previews', '/previews', undefined],
  ];
  const snapshot = {
    work: [{ id: 'fixture', status: 'working' }],
    agents: [],
    steps: [{ id: 'fixture', title: 'Workboard tab fixture step', status: 'open', parts: [{ kind: 'instruction', text: 'Check the tabs.' }] }],
    build: [{
      needs_you: { coverage: 'complete', cards: [] },
      shipped_14d: [{ date: '2026-12-03', dev: 1, train: 1 }],
      usage: { providers: [{ provider: 'claude', used_percent: 63 }] },
      system_count: 0,
    }],
  };
  srv.setTabBoard(snapshot);
  const routes = [
    '/', '/agents', '/agents/director', '/releases', '/steps', '/steps/fixture', '/usage',
    '/system', '/system/forge', '/system/machine', '/previews', '/previews/example-pr41',
  ];
  for (const viewport of [[1440, 900], [411, 793]]) {
    for (const path of routes) {
      const progress = step => console.error(`Workboard tabs ${viewport.join('x')} ${path}: ${step}`);
      await withPage(browser, srv.origin, path, viewport, {
        touch: viewport[0] === 411, captureIntervals: path === '/previews', progress,
      }, async (page, context) => {
        const nav = page.getByRole('navigation', { name: 'Work views', exact: true });
        const expectedHref = new URL(path, srv.origin).pathname.split('/').slice(0, 2).join('/');
        assert.equal(await nav.count(), 1, path);
        assert.equal(await nav.locator('button').count(), 0, path);
        const actual = await nav.locator('a.sub-tab').evaluateAll(links => links.map(link => [
          link.querySelector('.tw').textContent, link.getAttribute('href'), link.querySelector('.cnt')?.textContent,
        ]));
        assert.deepEqual(actual, tabs, path);
        assert.deepEqual(await nav.locator('a[aria-current="page"]').evaluateAll(links => links.map(link => link.getAttribute('href'))), [expectedHref], path);
        assert.equal(await nav.locator('a[href="/steps"] .cnt.has-wait').count(), 1, path);
        if (path === '/previews') {
          const system = nav.locator('a[href="/system"]');
          progress('focus System tab');
          await system.focus();
          const build = { ...snapshot.build[0], system_count: 2 };
          srv.setTabBoard({ ...snapshot, build: [build] });
          try {
            progress('trigger board refresh');
            await page.evaluate(() => window.__refreshCallbacks.forEach(refresh => refresh()));
            progress('wait for refreshed count');
            await system.filter({ hasText: '2' }).waitFor();
            assert.equal(await system.evaluate(link => link === document.activeElement), true);

            progress('Control-click System tab and wait for popup');
            const [destination] = await Promise.all([
              context.waitForEvent('page'),
              system.click({ modifiers: ['Control'] }),
            ]);
            progress('wait for popup URL');
            await destination.waitForURL(srv.origin + '/system');
            progress('bring popup to front');
            await destination.bringToFront();
            // The Workboard proof's subprocess deadline bounds this readiness wait.
            progress('wait for popup readiness');
            await waitForPageReady(destination, { timeout: 0 });
            progress('check active tab in popup');
            assert.equal(await destination.locator('a.sub-tab[href="/system"][aria-current="page"]').count(), 1);
          } finally {
            srv.setTabBoard(snapshot);
          }
        }
      });
    }
  }
}

async function run() {
  const workboardTabs = process.argv[2] === 'workboard-tabs';
  if (workboardTabs) console.error('Workboard tabs: start fixture server');
  const srv = await startFixtureServer();
  const { server, origin } = srv;
  const { chromium } = loadPlaywright();
  if (workboardTabs) console.error('Workboard tabs: launch Chromium');
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  const report = {};
  try {
    if (workboardTabs) {
      await proveWorkTabs(browser, srv);
      return;
    }
    // 1. Dashboard: bar chart mouse hover (300 ms delay, clamping, aria-describedby, dismissals) + accessible .chart-tbl parity
    report.dashboard = await withPage(browser, origin, '/', [1440, 900], { label: 'dashboard-tooltips' }, async page => {
      await page.locator('[data-shipped-panel] .fbar-col').first().waitFor({ state: 'visible' });
      const init = await tipState(page);
      assert.equal(init.count, 1, 'Dashboard has one .tip element');
      assert.equal(init.hidden, true, 'Dashboard #tip starts hidden');
      assert.equal(init.role, 'tooltip', '#tip has role=tooltip');
      assert.equal(init.outsideRoot, true, '#tip sits outside [data-page-root]');

      const lastBar = page.locator('[data-shipped-panel] .fbar-col').last();
      const wantTip = await lastBar.getAttribute('data-tip');
      assert.ok(wantTip && wantTip.includes('shipped') && wantTip.includes('today') && wantTip.includes('0 awaiting publication'), `unexpected bar tip: ${wantTip}`);
      const box = await lastBar.boundingBox();
      await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
      await page.waitForTimeout(150);
      assert.equal((await tipState(page)).hidden, true, 'tooltip must wait 300 ms before showing');
      await page.waitForTimeout(230);
      const shown = await tipState(page);
      assert.equal(shown.hidden, false, 'Dashboard bar tooltip appears after 300 ms');
      assert.equal(shown.text, wantTip, 'Dashboard bar tooltip matches data-tip');
      assert.ok(shown.rect.left >= 4 && shown.rect.right <= shown.vw - 4, `tooltip clipped horizontally: ${JSON.stringify(shown.rect)} vw=${shown.vw}`);
      assert.ok(shown.rect.top >= 4 && shown.rect.bottom <= shown.vh - 4, `tooltip clipped vertically: ${JSON.stringify(shown.rect)} vh=${shown.vh}`);
      assert.equal(await lastBar.getAttribute('aria-label'), wantTip, 'D94 bar aria-label matches data-tip');
      assert.equal(await lastBar.getAttribute('aria-describedby'), null, 'aria-describedby omits #tip when aria-label already equals data-tip');

      // Keyboard/AT equivalent: folded data table under the bar chart carries the same day/shipped value
      const tableCol = await readChartTableColumn(page, '[data-shipped-panel]', -1);
      assert.ok(tableCol && tableCol.caption, 'Dashboard bar chart renders a captioned .chart-tbl inside Show numbers');
      assert.ok(wantTip.includes(`${tableCol.shipped} shipped`),
        `Dashboard .chart-tbl (${JSON.stringify(tableCol)}) must match bar tip (${wantTip})`);

      await page.keyboard.press('Escape');
      assert.equal((await tipState(page)).hidden, true, 'Escape dismisses tooltip');
      assert.equal(await lastBar.getAttribute('aria-describedby'), null, 'aria-describedby removed on hide');

      const firstBar = page.locator('[data-shipped-panel] .fbar-col').first();
      assert.equal((await hoverTip(page, firstBar)).hidden, false, 'first bar tooltip shows');
      await page.evaluate(() => window.dispatchEvent(new Event('scroll')));
      assert.equal((await tipState(page)).hidden, true, 'scroll dismisses tooltip');

      await page.mouse.move(5, 5);
      assert.equal((await hoverTip(page, firstBar)).hidden, false);
      await page.evaluate(() => window.dispatchEvent(new Event('blur')));
      assert.equal((await tipState(page)).hidden, true, 'window blur dismisses tooltip');

      await page.mouse.move(5, 5);
      assert.equal((await hoverTip(page, firstBar)).hidden, false);
      await page.mouse.move(5, 5);
      assert.equal((await tipState(page)).hidden, true, 'moving pointer off dismisses tooltip');
      await lastBar.click();
      await page.mouse.move(5, 5);
      assert.equal((await tipState(page)).hidden, true, 'a mouse click does not pin the chart tooltip');
      return { wantTip, clamped: true, tableAccessible: true };
    });

    // 2. Releases: bar chart reading + folded accessible .chart-tbl parity (including no-data day)
    report.releases = await withPage(browser, origin, '/releases', [1440, 900], { label: 'releases-tooltips' }, async page => {
      const bar = page.locator('[data-rel-chart-slot] .fbar-col').first();
      await bar.waitFor({ state: 'visible' });
      const wantTip = await bar.getAttribute('data-tip');
      const st = await hoverTip(page, bar);
      assert.equal(st.hidden, false, 'Releases bar tooltip appears');
      assert.equal(st.text, wantTip);
      const tableCol = await readChartTableColumn(page, '[data-rel-chart-slot]', 0);
      assert.ok(tableCol && wantTip.includes('dev installs: no data') && tableCol.shipped === '—no data',
        `Releases .chart-tbl (${JSON.stringify(tableCol)}) must match no-data bar tip (${wantTip})`);
      const todayBar = page.locator('[data-rel-chart-slot] .fbar-col').last();
      const todayTip = await todayBar.getAttribute('data-tip');
      const todayCol = await readChartTableColumn(page, '[data-rel-chart-slot]', -1);
      assert.ok(todayCol && todayTip && todayTip.includes(`${todayCol.shipped} shipped, `) && todayTip.endsWith(' · today'),
        `Releases .chart-tbl (${JSON.stringify(todayCol)}) must match today bar tip (${todayTip})`);
      return { wantTip, todayTip, tableAccessible: true };
    });

    // 2b. Touch tap-to-read on shipped chart bars (D94): both Dashboard and Releases open #tip on touch tap,
    // switch bars, toggle off on re-tap, and dismiss on outside tap without affecting unrelated touch behavior.
    const tapBar = async (page, cdp, locator) => {
      await locator.scrollIntoViewIfNeeded();
      const box = await locator.boundingBox();
      assert.ok(box && box.width > 0 && box.height > 0, 'tapped bar must have positive box');
      const x = Math.round(box.x + box.width / 2);
      const y = Math.round(box.y + box.height / 2);
      await cdp.send('Input.dispatchTouchEvent', {
        type: 'touchStart',
        touchPoints: [{ x, y, radiusX: 4, radiusY: 4, force: 1, id: 11 }],
      });
      await page.waitForTimeout(30);
      await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
      await page.waitForTimeout(40);
      return tipState(page);
    };
    const tapOutside = async (page, cdp) => {
      await cdp.send('Input.dispatchTouchEvent', {
        type: 'touchStart',
        touchPoints: [{ x: 4, y: 4, radiusX: 4, radiusY: 4, force: 1, id: 12 }],
      });
      await page.waitForTimeout(20);
      await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
      await page.waitForTimeout(40);
      return tipState(page);
    };
    report.dashboardTouchChart = await withPage(browser, origin, '/', [750, 665], { touch: true, label: 'dashboard-chart-touch-750' }, async (page, context) => {
      const cdp = await context.newCDPSession(page);
      const firstBar = page.locator('[data-shipped-panel] .ship-col').first();
      const lastBar = page.locator('[data-shipped-panel] .ship-col').last();
      await lastBar.waitFor({ state: 'visible' });
      const firstTip = await firstBar.getAttribute('data-tip');
      const lastTip = await lastBar.getAttribute('data-tip');
      const tappedLast = await tapBar(page, cdp, lastBar);
      assert.equal(tappedLast.hidden, false, 'Dashboard touch tap on shipped bar opens #tip');
      assert.equal(tappedLast.text, lastTip);
      assert.ok(tappedLast.rect.left >= 4 && tappedLast.rect.right <= tappedLast.vw - 4, `Dashboard touch tip clipped X: ${JSON.stringify(tappedLast.rect)}`);
      assert.ok(tappedLast.rect.top >= 4 && tappedLast.rect.bottom <= tappedLast.vh - 4, `Dashboard touch tip clipped Y: ${JSON.stringify(tappedLast.rect)}`);
      const tappedFirst = await tapBar(page, cdp, firstBar);
      assert.equal(tappedFirst.hidden, false, 'Dashboard touch tap on another bar switches #tip');
      assert.equal(tappedFirst.text, firstTip);
      const retappedFirst = await tapBar(page, cdp, firstBar);
      assert.equal(retappedFirst.hidden, true, 'Dashboard re-tapping active bar dismisses #tip');
      await tapBar(page, cdp, lastBar);
      const outside = await tapOutside(page, cdp);
      assert.equal(outside.hidden, true, 'Dashboard outside touch tap dismisses #tip');
      return { firstTip, lastTip, touchTap: true };
    });
    report.releasesTouchChart = await withPage(browser, origin, '/releases', [411, 793], { touch: true, label: 'releases-chart-touch-411' }, async (page, context) => {
      const cdp = await context.newCDPSession(page);
      const firstBar = page.locator('[data-rel-chart-slot] .ship-col').first();
      const lastBar = page.locator('[data-rel-chart-slot] .ship-col').last();
      await lastBar.waitFor({ state: 'visible' });
      const firstTip = await firstBar.getAttribute('data-tip');
      const lastTip = await lastBar.getAttribute('data-tip');
      const tappedFirst = await tapBar(page, cdp, firstBar);
      assert.equal(tappedFirst.hidden, false, 'Releases touch tap on no-data bar opens #tip');
      assert.equal(tappedFirst.text, firstTip);
      assert.ok(tappedFirst.rect.left >= 4 && tappedFirst.rect.right <= tappedFirst.vw - 4, `Releases touch tip clipped X: ${JSON.stringify(tappedFirst.rect)}`);
      assert.ok(tappedFirst.rect.top >= 4 && tappedFirst.rect.bottom <= tappedFirst.vh - 4, `Releases touch tip clipped Y: ${JSON.stringify(tappedFirst.rect)}`);
      const tappedLast = await tapBar(page, cdp, lastBar);
      assert.equal(tappedLast.hidden, false, 'Releases touch tap on today bar switches #tip');
      assert.equal(tappedLast.text, lastTip);
      const outside = await tapOutside(page, cdp);
      assert.equal(outside.hidden, true, 'Releases outside touch tap dismisses #tip');
      return { firstTip, lastTip, touchTap: true };
    });

    // 3. Steps: .tl-seg hover reading + keyboard focus on .sk-bar revealing complete per-stage timeline reading
    // (Fixture data only: live backend build.stuck producer gap is already known.)
    report.steps = await withPage(browser, origin, '/steps', [1440, 900], { label: 'steps-tooltips' }, async page => {
      const seg = page.locator('[data-stuck] .tl-seg[data-tip]').first();
      await seg.waitFor({ state: 'visible' });
      const wantTip = await seg.getAttribute('data-tip');
      assert.ok(wantTip && wantTip.length > 0, 'stuck bar segment carries data-tip');
      const segState = await hoverTip(page, seg);
      assert.equal(segState.hidden, false, 'Steps timeline segment tooltip appears on hover');
      assert.equal(segState.text, wantTip);
      await page.mouse.move(5, 5);

      const bar = page.locator('[data-stuck] .sk-bar[role="img"]').first();
      assert.equal(await bar.getAttribute('tabindex'), '0', '.sk-bar is keyboard-focusable');
      const barLabel = await bar.getAttribute('aria-label');
      assert.ok(barLabel && barLabel.includes(wantTip), `bar aria-label (${barLabel}) includes segment (${wantTip})`);
      const focused = await focusTip(page, bar);
      assert.equal(focused.hidden, false, 'Steps timeline bar tooltip opens on keyboard focus');
      assert.equal(focused.text, barLabel);
      assert.equal(await bar.getAttribute('aria-describedby'), null, 'identical aria-label not duplicated in aria-describedby');
      await page.keyboard.press('Escape');
      assert.equal((await tipState(page)).hidden, true, 'Escape hides focused timeline tooltip');
      return { wantTip, keyboardTimelineTip: barLabel, fixtureOnly: true };
    });

    // 4. Agents: keyboard focus, real refresh live update + node removal, retained multi-root parking, marks & D92
    srv.resetAgents();
    report.agents = await withPage(browser, origin, '/agents', [1440, 900], { captureIntervals: true, label: 'agents-tooltips' }, async page => {
      await page.locator('.am3-n').first().waitFor({ state: 'visible' });
      const targetNode = page.locator('.am3-n[data-id="an-ren"]');
      await targetNode.waitFor({ state: 'visible' });
      const targetId = 'an-ren';
      const nodeTip = await targetNode.getAttribute('data-tip');
      const origLabel = await targetNode.getAttribute('aria-label');
      assert.ok(nodeTip && nodeTip.includes('·'), `expected node tip with route/state: ${nodeTip}`);

      const focused = await focusTip(page, targetNode);
      assert.equal(focused.hidden, false, 'Agents node tooltip shows on keyboard focus');
      assert.equal(focused.text, nodeTip);
      assert.equal(await targetNode.getAttribute('aria-label'), origLabel, 'aria-label preserved verbatim');
      assert.equal(await targetNode.getAttribute('aria-describedby'), null, 'identical aria-label not duplicated in aria-describedby');

      // Real Agents refresh callback (om-page-agents.js:1892 -> /api/om?view=agents -> om-agent-map.js:485-502 reuse)
      const updatedAgents = srv.baseAgents().map(a => a.node === targetId
        ? { ...a, title: 'Analyst Updated Route', model: 'opus-next', effort: 'high' }
        : a);
      srv.setAgents(updatedAgents);
      await page.evaluate(() => { for (const fn of window.__refreshCallbacks || []) fn(); });
      await page.waitForFunction(
        ({ id }) => document.querySelector(`.am3-n[data-id="${id}"]`)?.getAttribute('data-tip')?.includes('Analyst Updated Route'),
        { id: targetId },
        { timeout: 5000 },
      );
      await page.waitForTimeout(40);
      const afterRefresh = await tipState(page);
      const sameNodeFocused = await page.evaluate(id => document.activeElement === document.querySelector(`.am3-n[data-id="${id}"]`), targetId);
      assert.equal(sameNodeFocused, true, 'real refresh reused focused Analyst node');
      assert.equal(afterRefresh.hidden, false, 'tooltip stays open on reused focused node after real refresh');
      assert.ok(afterRefresh.text.includes('Analyst Updated Route'), `tooltip must live-update on real refresh, got: ${afterRefresh.text}`);

      // Removing the focused node via real refresh hides the tooltip cleanly
      srv.setAgents(srv.baseAgents().filter(a => a.node !== targetId));
      await page.evaluate(() => { for (const fn of window.__refreshCallbacks || []) fn(); });
      await page.waitForFunction(
        ({ id }) => !document.querySelector(`.am3-n[data-id="${id}"]`),
        { id: targetId },
        { timeout: 5000 },
      );
      await page.waitForTimeout(40);
      assert.equal((await tipState(page)).hidden, true, 'removing active anchor via real refresh hides tooltip');

      // Restore base roster for mark & drawer checks
      srv.resetAgents();
      await page.evaluate(() => { for (const fn of window.__refreshCallbacks || []) fn(); });
      await page.waitForFunction(
        ({ id }) => Boolean(document.querySelector(`.am3-n[data-id="${id}"]`)),
        { id: targetId },
        { timeout: 5000 },
      );

      const silent = page.locator('.am3-n [data-route-mark="silent"]').first();
      await silent.waitFor({ state: 'visible' });
      const silentTip = await silent.getAttribute('data-tip');
      assert.ok(silentTip.startsWith('Silent:'), `unexpected silent tip: ${silentTip}`);
      assert.equal((await hoverTip(page, silent)).text, silentTip, 'silent mark tooltip matches');

      const fb = page.locator('.am3-n [data-route-mark="fallback"]').first();
      await fb.waitFor({ state: 'visible' });
      const fbTip = await fb.getAttribute('data-tip');
      assert.ok(fbTip.startsWith('Fallback route:'), `unexpected fallback tip: ${fbTip}`);
      assert.equal((await hoverTip(page, fb)).text, fbTip, 'fallback mark tooltip matches');

      const health = page.locator('.am3-n .hb[data-health]').first();
      await health.waitFor({ state: 'visible' });
      const healthTip = await health.getAttribute('data-tip');
      assert.equal((await hoverTip(page, health)).text, healthTip, 'seat health mark shows full sentence on map');
      await health.click();
      const drawerHealth = page.locator('.hb-dd .hb').first();
      await drawerHealth.waitFor({ state: 'visible' });
      await page.mouse.move(5, 5);
      assert.equal((await hoverTip(page, drawerHealth)).hidden, true, 'D92: drawer seat health repeating visible text must stay hidden');

      await page.keyboard.press('Escape');
      await page.locator('[data-am-detail="0"]').click();
      const chip = page.locator('.am3-n.t-chip[data-tip]').first();
      await chip.waitFor({ state: 'visible' });
      const chipTip = await chip.getAttribute('data-tip');
      assert.equal((await hoverTip(page, chip)).text, chipTip, 'chip node shows route and state on hover');

      const pmk = page.locator('.pmk[data-tip]').first();
      if (await pmk.count()) {
        const pmkTip = await pmk.getAttribute('data-tip');
        assert.equal((await hoverTip(page, pmk)).text, pmkTip, 'platform mark shows name on hover');
      }

      // Multi-root retention across mount and removal.
      const multiRoot = await page.evaluate(async () => {
        const host = document.createElement('section');
        host.innerHTML = '';
        const root2 = document.createElement('div');
        root2.className = 'vp';
        root2.setAttribute('data-page-root', '');
        const page2 = document.createElement('div');
        page2.className = 'page';
        const owner = document.createElement('div');
        owner.setAttribute('data-om-bar-owner', '');
        const btn2 = document.createElement('button');
        btn2.type = 'button';
        btn2.className = 'btn';
        btn2.textContent = 'R2';
        btn2.setAttribute('data-tip', 'Retained root two tooltip');
        owner.append(btn2);
        page2.append(owner);
        root2.append(page2);
        host.append(root2);
        document.body.append(host);
        await window.CESite.boot(root2);

        const tipCount = document.querySelectorAll('.tip').length;
        btn2.scrollIntoView();
        await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
        btn2.focus({ preventScroll: true });
        await new Promise(r => setTimeout(r, 360));
        const tip = document.getElementById('tip');
        const openState = { hidden: tip.hidden, text: tip.textContent, desc: btn2.getAttribute('aria-describedby') };
        // Park the retained view.
        host.remove();
        await new Promise(r => setTimeout(r, 30));
        const parkedState = { hidden: tip.hidden, descAfterPark: btn2.getAttribute('aria-describedby') };
        return { tipCount, openState, parkedState };
      });
      assert.equal(multiRoot.tipCount, 1, 'booting a second retained root keeps exactly one shared #tip');
      assert.equal(multiRoot.openState.hidden, false, 'second retained root opens shared #tip');
      assert.equal(multiRoot.openState.text, 'Retained root two tooltip');
      assert.equal(multiRoot.openState.desc, 'tip', 'aria-describedby attached on second root');
      assert.equal(multiRoot.parkedState.hidden, true, 'parking retained root hides active #tip');
      assert.equal(multiRoot.parkedState.descAfterPark, null, 'parking retained root clears aria-describedby');

      const cdp = await page.context().newCDPSession(page);
      const listenerCount = async (expression, depth = 1) => {
        const { result } = await cdp.send('Runtime.evaluate', { expression });
        try {
          const { listeners } = await cdp.send('DOMDebugger.getEventListeners', { objectId: result.objectId, depth });
          return listeners.length;
        } finally {
          await cdp.send('Runtime.releaseObject', { objectId: result.objectId });
        }
      };
      await page.evaluate(() => {
        const query = matchMedia('(pointer: coarse)');
        const intervals = new Set();
        const { matchMedia: media, setInterval: start, clearInterval: stop } = window;
        window.matchMedia = value => value === query.media ? query : media(value);
        window.setInterval = (callback, delay, ...args) => {
          const id = start(callback, delay, ...args);
          if (delay === 30000) intervals.add(id);
          return id;
        };
        window.clearInterval = id => { intervals.delete(id); stop(id); };
        const root = document.createElement('div');
        root.dataset.pageRoot = '';
        root.innerHTML = '<div class="page" data-om-place="browser"><main data-om-mount="files"></main></div>';
        window.bootProbe = { query, intervals, root, restore: () => {
          Object.assign(window, { matchMedia: media, setInterval: start, clearInterval: stop });
        } };
      });
      const counts = async () => ({
        document: await listenerCount('document'),
        window: await listenerCount('window'),
        root: await listenerCount('bootProbe.root', -1),
        media: await listenerCount('bootProbe.query'),
        intervals: await page.evaluate(() => bootProbe.intervals.size),
      });
      const baseline = await counts();
      try {
        for (let i = 0; i < 3; i++) {
          await page.evaluate(async () => {
            document.body.append(bootProbe.root);
            await window.CESite.boot(bootProbe.root);
          });
          const mounted = await counts();
          assert.ok(mounted.document > baseline.document && mounted.root > baseline.root, 'the view registers listeners');
          assert.equal(mounted.media, baseline.media + 1, 'one pointer media listener');
          assert.equal(mounted.intervals, baseline.intervals + 1, 'one top-bar refresh interval');
          await page.evaluate(() => {
            bootProbe.root.remove();
            window.CESite.dispose?.(bootProbe.root);
          });
          assert.deepEqual(await counts(), baseline, 'discarding the view releases its listeners and interval');
        }
      } finally {
        await page.evaluate(() => {
          bootProbe.restore();
          delete window.bootProbe;
        });
        await cdp.detach();
      }

      return { nodeTip, liveUpdatedTip: afterRefresh.text, chipTip, silentTip, fbTip, healthTip, multiRootOk: true };
    });

    // 4b. Agents at 411x793 with 2x pinch zoom (visualViewport sizing, wrapping & offset-aware clamping)
    srv.resetAgents();
    report.agentsZoom = await withPage(browser, origin, '/agents', [411, 793], { touch: true, label: 'agents-zoom-411' }, async (page, context) => {
      await page.locator('.am3-n').first().waitFor({ state: 'visible' });
      const cdp = await context.newCDPSession(page);
      await cdp.send('Emulation.setPageScaleFactor', { pageScaleFactor: 2 });
      await page.waitForTimeout(60);
      const targetNode = page.locator('.am3-n[data-id="an-ren"]');
      await targetNode.waitFor({ state: 'visible' });
      const wantTip = await targetNode.getAttribute('data-tip');
      const st = await focusTip(page, targetNode);
      assert.equal(st.hidden, false, 'zoomed 411 px Agents node tooltip opens on focus');
      assert.equal(st.text, wantTip);
      assert.ok(st.scale >= 1.9, `expected 2x visualViewport scale, got ${st.scale}`);
      assert.ok(st.rect.left >= st.vx + 3.5, `zoomed tooltip left (${st.rect.left}) outside visualViewport left (${st.vx})`);
      assert.ok(st.rect.right <= st.vx + st.vw - 3.5, `zoomed tooltip right (${st.rect.right}) clipped past visualViewport right (${st.vx + st.vw})`);
      assert.ok(st.rect.top >= st.vy + 3.5, `zoomed tooltip top (${st.rect.top}) outside visualViewport top (${st.vy})`);
      assert.ok(st.rect.bottom <= st.vy + st.vh - 3.5, `zoomed tooltip bottom (${st.rect.bottom}) clipped past visualViewport bottom (${st.vy + st.vh})`);
      return { scale: st.scale, vx: st.vx, vw: st.vw, rect: st.rect };
    });

    // 4c. Agents at 411x793 with genuine Chromium 5x pinch and nonzero visualViewport offsets (a5.2)
    srv.resetAgents();
    report.agentsPinch5x = await withPage(browser, origin, '/agents', [411, 793], { touch: true, label: 'agents-pinch-5x-411' }, async (page, context) => {
      const targetNode = page.locator('.am3-n[data-id="an-ren"]');
      await targetNode.waitFor({ state: 'visible' });
      const wantTip = await targetNode.getAttribute('data-tip');
      const origLabel = await targetNode.getAttribute('aria-label');
      const box = await targetNode.boundingBox();
      assert.ok(box && box.width > 0 && box.height > 0, 'Analyst node must be measurable');
      const cdp = await context.newCDPSession(page);
      await cdp.send('Input.synthesizePinchGesture', {
        x: Math.round(box.x + box.width / 2),
        y: Math.round(box.y + box.height / 2),
        scaleFactor: 5,
        relativeSpeed: 800,
        gestureSourceType: 'mouse',
      });
      await page.waitForTimeout(120);
      const st = await focusTip(page, targetNode);
      assert.equal(st.hidden, false, '5x pinched 411 px Agents Analyst tooltip opens on focus');
      assert.equal(st.text, wantTip, '5x pinched tooltip must retain full text');
      assert.equal(await targetNode.getAttribute('aria-label'), origLabel, '5x pinched Analyst aria-label preserved verbatim');
      assert.ok(st.scale >= 4.5, `expected ~5x genuine pinch visualViewport scale, got ${st.scale}`);
      assert.ok(st.vx > 0 && st.vy > 0, `expected nonzero visualViewport offsets after 5x pinch, got vx=${st.vx} vy=${st.vy}`);
      assert.ok(st.rect.left >= st.vx + 3.5, `5x pinched tooltip left (${st.rect.left}) outside visualViewport left (${st.vx})`);
      assert.ok(st.rect.right <= st.vx + st.vw - 3.5, `5x pinched tooltip right (${st.rect.right}) clipped past visualViewport right (${st.vx + st.vw})`);
      assert.ok(st.rect.top >= st.vy + 3.5, `5x pinched tooltip top (${st.rect.top}) outside visualViewport top (${st.vy})`);
      assert.ok(st.rect.bottom <= st.vy + st.vh - 3.5, `5x pinched tooltip bottom (${st.rect.bottom}) clipped past visualViewport bottom (${st.vy + st.vh})`);
      assert.equal(st.overflows.x, false, `5x pinched tooltip horizontally clips text: ${JSON.stringify(st.overflows)}`);
      assert.equal(st.overflows.y, false, `5x pinched tooltip vertically clips text: ${JSON.stringify(st.overflows)}`);
      return { scale: st.scale, vx: st.vx, vy: st.vy, vw: st.vw, vh: st.vh, rect: st.rect, overflows: st.overflows };
    });

    // 5. Previews: wide trusted 575 ms pen/touch activation (no silent hold!), compact trusted hold, Escape invalidation,
    //    real v3.2.6.1 pinned om-ui.js checks, and strict non-takeover / XSS validation.
    report.previewsWide = {};
    for (const dims of [[1440, 900], [750, 665]]) {
      report.previewsWide[dims[0]] = await withPage(browser, origin, '/previews', dims, { touch: dims[0] < 800, label: `previews-wide-${dims[0]}` }, async (page, context) => {
        const refresh = await mountTooltipRefresh(page);
        assert.equal((await hoverTip(page, refresh)).hidden, true, `Previews Refresh at ${dims[0]}px must not repeat visible label`);
        assert.equal((await focusTip(page, refresh)).hidden, true, `Previews Refresh focus at ${dims[0]}px must not repeat visible label`);
        const cdp = await context.newCDPSession(page);
        const penPress = await trustedPress(page, cdp, TOOLTIP_REFRESH, { pointerType: 'pen', holdMs: 575 });
        assert.equal(penPress.trustedDown, true, 'wide pen press must be trusted');
        assert.equal(penPress.downType, 'pen');
        assert.equal(penPress.held.hidden, true, `wide Refresh at ${dims[0]}px must not open tooltip on 575 ms pen press`);
        assert.equal(penPress.tipHoldCount, 0, `kitOn must not arm tip-hold on worded Refresh at ${dims[0]}px`);
        assert.equal(penPress.clicks, 1, `wide Refresh at ${dims[0]}px must activate on 575 ms pen press (no silent cancel)`);

        let touchClicks = null;
        if (dims[0] < 800) {
          const touchPress = await trustedPress(page, cdp, TOOLTIP_REFRESH, { pointerType: 'touch', holdMs: 575 });
          assert.equal(touchPress.trustedDown, true, 'wide touch press must be trusted');
          assert.equal(touchPress.held.hidden, true, 'wide Refresh at 750px must not open tooltip on 575 ms touch press');
          assert.equal(touchPress.tipHoldCount, 0, 'kitOn must not arm tip-hold on worded Refresh touch at 750px');
          assert.equal(touchPress.clicks, 1, 'wide Refresh at 750px must activate on 575 ms touch press');
          touchClicks = touchPress.clicks;
        }
        return { penClicks: penPress.clicks, touchClicks };
      });
    }

    report.previews = await withPage(browser, origin, '/previews', [411, 793], { touch: true, label: 'previews-compact-and-compat' }, async (page, context) => {
      const cdp = await context.newCDPSession(page);
      const refresh = await mountTooltipRefresh(page);
      const focusRes = await focusTip(page, refresh);
      assert.equal(focusRes.hidden, false, 'collapsed .to-ic shows tooltip on keyboard focus under 600px');
      assert.equal(focusRes.text, 'Refresh');
      await page.keyboard.press('Escape');
      assert.equal((await tipState(page)).hidden, true);

      // Escape at 180 ms during a trusted touch hold MUST invalidate the pending 500 ms kit timer
      const escaped = await trustedPress(page, cdp, TOOLTIP_REFRESH, {
        pointerType: 'touch',
        holdMs: 575,
        midMs: 180,
        onMid: async () => { await page.keyboard.press('Escape'); },
      });
      assert.equal(escaped.trustedDown, true);
      assert.equal(escaped.midHidden, true);
      assert.equal(escaped.held.hidden, true, 'Escape at 180 ms must prevent late 500 ms tooltip open');
      assert.equal(escaped.tipHoldCount, 0, 'Escape at 180 ms must cancel kitOn pending hold timer');

      // Viewport resize at 180 ms during a trusted touch hold also invalidates pending hold
      const resized = await trustedPress(page, cdp, TOOLTIP_REFRESH, {
        pointerType: 'touch',
        holdMs: 575,
        midMs: 180,
        onMid: async () => { await page.evaluate(() => window.dispatchEvent(new Event('resize'))); },
      });
      assert.equal(resized.held.hidden, true, 'resize at 180 ms must invalidate pending hold');
      assert.equal(resized.tipHoldCount, 0, 'resize at 180 ms must cancel kitOn pending hold timer');

      // Trusted 575 ms touch hold then drag past threshold so Chromium emits pointercancel:
      // first subsequent Enter on focused Refresh must activate it (a5.1).
      const cancelBox = await refresh.boundingBox();
      assert.ok(cancelBox && cancelBox.width > 0 && cancelBox.height > 0, 'Refresh button must be measurable for pointercancel regression');
      const cx = Math.round(cancelBox.x + cancelBox.width / 2);
      const cy = Math.round(cancelBox.y + cancelBox.height / 2);
      await refresh.evaluate(el => {
        window.__cancelProbe = { trustedDown: false, pointerCancels: 0, trustedCancel: false, tipHoldCount: 0, clicks: 0 };
        const onDown = e => { window.__cancelProbe.trustedDown = e.isTrusted; };
        const onCancel = e => { window.__cancelProbe.pointerCancels += 1; if (e.isTrusted) window.__cancelProbe.trustedCancel = true; };
        const onHold = () => { window.__cancelProbe.tipHoldCount += 1; };
        const onClick = e => { if (e.isTrusted) window.__cancelProbe.clicks += 1; };
        el.addEventListener('pointerdown', onDown, true);
        el.addEventListener('pointercancel', onCancel, true);
        el.addEventListener('tip-hold', onHold);
        el.addEventListener('click', onClick);
        window.__cancelProbeCleanup = () => {
          el.removeEventListener('pointerdown', onDown, true);
          el.removeEventListener('pointercancel', onCancel, true);
          el.removeEventListener('tip-hold', onHold);
          el.removeEventListener('click', onClick);
        };
      });
      let cancelEnterResult;
      try {
        await cdp.send('Input.dispatchTouchEvent', {
          type: 'touchStart',
          touchPoints: [{ x: cx, y: cy, radiusX: 4, radiusY: 4, force: 1, id: 1 }],
        });
        await page.waitForTimeout(575);
        const heldBeforeDrag = await tipState(page);
        for (const dy of [12, 28, 52, 84, 120]) {
          await cdp.send('Input.dispatchTouchEvent', {
            type: 'touchMove',
            touchPoints: [{ x: cx, y: Math.max(2, cy - dy), radiusX: 4, radiusY: 4, force: 1, id: 1 }],
          });
          await page.waitForTimeout(16);
        }
        await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
        await page.waitForTimeout(80);
        const afterCancel = await page.evaluate(() => ({ ...window.__cancelProbe }));
        await refresh.focus();
        await page.keyboard.press('Enter');
        await page.waitForTimeout(80);
        const afterFirstEnter = await page.evaluate(() => ({ ...window.__cancelProbe }));
        cancelEnterResult = { heldBeforeDrag, afterCancel, afterFirstEnter };
      } finally {
        await page.evaluate(() => { window.__cancelProbeCleanup?.(); delete window.__cancelProbeCleanup; delete window.__cancelProbe; });
      }
      assert.equal(cancelEnterResult.afterCancel.trustedDown, true, 'a5.1 touch hold must be trusted');
      assert.equal(cancelEnterResult.heldBeforeDrag.hidden, false, 'a5.1 575 ms touch hold must open Refresh tooltip before drag');
      assert.equal(cancelEnterResult.heldBeforeDrag.text, 'Refresh');
      assert.equal(cancelEnterResult.afterCancel.tipHoldCount, 1, 'a5.1 575 ms touch hold must trigger tip-hold');
      assert.ok(cancelEnterResult.afterCancel.pointerCancels >= 1 && cancelEnterResult.afterCancel.trustedCancel,
        `a5.1 drag past threshold must emit trusted Chromium pointercancel, got ${JSON.stringify(cancelEnterResult.afterCancel)}`);
      assert.equal(cancelEnterResult.afterCancel.clicks, 0, 'a5.1 pointercancel must not click Refresh');
      assert.equal(cancelEnterResult.afterFirstEnter.clicks, 1,
        `a5.1 first Enter on focused Refresh after held pointercancel must activate it, got clicks=${cancelEnterResult.afterFirstEnter.clicks}`);

      // Next valid trusted 575 ms touch hold after invalidations works cleanly
      const touchHold = await trustedPress(page, cdp, TOOLTIP_REFRESH, { pointerType: 'touch', holdMs: 575, waitRelease: true });
      assert.equal(touchHold.trustedDown, true);
      assert.equal(touchHold.midHidden, true, 'touch hold must wait 500 ms');
      assert.equal(touchHold.held.hidden, false, 'next valid touch hold shows tooltip at 500 ms');
      assert.equal(touchHold.held.text, 'Refresh');
      assert.equal(touchHold.clicks, 0, 'following click must not activate touch-held compact control');
      assert.equal(touchHold.afterUpHidden, false, 'tooltip remains visible briefly after release');
      assert.equal(touchHold.afterReleaseHidden, true, 'tooltip hides 1.5 s after release');

      // Trusted 575 ms pen hold + immediate dismissal on next touch
      const penHold = await trustedPress(page, cdp, TOOLTIP_REFRESH, { pointerType: 'pen', holdMs: 575, waitRelease: false, dismissNextTouch: true });
      assert.equal(penHold.trustedDown, true);
      assert.equal(penHold.downType, 'pen');
      assert.equal(penHold.midHidden, true, 'pen hold must wait 500 ms');
      assert.equal(penHold.held.hidden, false, 'pen hold shows tooltip at 500 ms');
      assert.equal(penHold.held.text, 'Refresh');
      assert.equal(penHold.clicks, 0, 'following click must not activate pen-held compact control');
      assert.equal(penHold.dismissedByNextTouch, true, 'next touch dismisses held tooltip immediately');

      // Strict non-takeover, XSS literal safety, oversized/blank rejection, and stray custom tip-hold fencing
      const compat = await page.evaluate(async () => {
        const host = document.querySelector('[data-page-root] main') || document.querySelector('[data-page-root] .page');
        const mk = (tag, attrs = {}, text = '') => {
          const el = document.createElement(tag);
          for (const [k, v] of Object.entries(attrs)) { if (v === true) el[k] = true; else el.setAttribute(k, v); }
          if (text) el.textContent = text;
          return el;
        };
        const mkToIc = (tag, cls, label, extra = {}) => {
          const el = mk(tag, { class: cls, 'aria-label': label, ...extra });
          el.append(mk('span', { class: 'lbl' }, label));
          return el;
        };
        const wrap = mk('div', { id: 'tip-compat-probe' });
        wrap.style.cssText = 'display:flex;gap:8px;padding:12px;';
        const v3261 = mkToIc('button', 'btn to-ic', 'Sync now', { type: 'button', 'aria-describedby': 'keep-desc' });
        const keepDesc = mk('span', { id: 'keep-desc' }, 'Extra help');
        const fakeSpan = mkToIc('span', 'to-ic', 'Fake span');
        fakeSpan.firstElementChild.style.display = 'none';
        const disabledBtn = mkToIc('button', 'btn to-ic', 'Disabled action', { type: 'button', disabled: true });
        const priBtn = mkToIc('button', 'btn pri to-ic', 'Save', { type: 'button' });
        const titleEl = mk('button', { type: 'button', class: 'btn', title: 'Native title only' }, 'TitleBtn');
        const ariaOnly = mk('button', { type: 'button', class: 'btn', 'aria-label': 'Generic aria label' }, 'AriaBtn');
        const xssEl = mk('button', { type: 'button', class: 'btn', 'data-tip': '<img src=x onerror="window.__xss=1"> literal', 'aria-describedby': 'keep-desc' }, 'Safe');
        const blankEl = mk('button', { type: 'button', class: 'btn', 'data-tip': '   \n\t  ' }, 'Blank');
        const hugeEl = mk('button', { type: 'button', class: 'btn', 'data-tip': 'x'.repeat(600) }, 'Huge');
        wrap.append(v3261, keepDesc, fakeSpan, disabledBtn, priBtn, titleEl, ariaOnly, xssEl, blankEl, hugeEl);
        host.append(wrap);

        const tip = document.getElementById('tip');
        const probeMouse = async el => {
          const b = el.getBoundingClientRect();
          el.dispatchEvent(new PointerEvent('pointerover', { bubbles: true, pointerType: 'mouse', clientX: b.left + 2, clientY: b.top + 2 }));
          await new Promise(res => setTimeout(res, 350));
          const res = { hidden: tip.hidden, text: tip.textContent, desc: el.getAttribute('aria-describedby') };
          document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
          return res;
        };

        // Stray tip-hold without an active eligible pointer gesture is ignored by fencing
        v3261.dispatchEvent(new CustomEvent('tip-hold', { bubbles: true }));
        const strayTipHoldIgnored = tip.hidden;

        // v3.2.6.1 collapsed .to-ic (no data-tip) opens on hover + focus
        const v3261Mouse = await probeMouse(v3261);
        v3261.focus();
        await new Promise(res => setTimeout(res, 350));
        const v3261Focus = { hidden: tip.hidden, text: tip.textContent };
        document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
        v3261.blur();

        const rejected = {};
        for (const [k, el] of Object.entries({ fakeSpan, disabledBtn, priBtn, titleEl, ariaOnly, blankEl, hugeEl })) {
          const mouse = await probeMouse(el);
          el.dispatchEvent(new CustomEvent('tip-hold', { bubbles: true }));
          rejected[k] = mouse.hidden && tip.hidden;
        }

        const xssRes = await probeMouse(xssEl);
        const xssImgCount = tip.querySelectorAll('img').length;
        const xssDescAfter = xssEl.getAttribute('aria-describedby');
        wrap.remove();
        return {
          strayTipHoldIgnored, v3261Mouse, v3261Focus, rejected, xssRes, xssImgCount,
          xssFired: Boolean(window.__xss), xssDescAfter,
        };
      });

      assert.equal(compat.strayTipHoldIgnored, true, 'unfenced stray tip-hold must be ignored');
      assert.equal(compat.v3261Mouse.hidden, false, 'v3.2.6.1 collapsed .to-ic opens on mouse hover');
      assert.equal(compat.v3261Mouse.text, 'Sync now');
      assert.equal(compat.v3261Focus.hidden, false, 'v3.2.6.1 collapsed .to-ic opens on keyboard focus');
      assert.equal(compat.v3261Focus.text, 'Sync now');
      for (const [k, ok] of Object.entries(compat.rejected)) assert.equal(ok, true, `${k} must never open tooltip`);
      assert.equal(compat.xssRes.hidden, false, 'valid literal data-tip opens');
      assert.equal(compat.xssRes.text, '<img src=x onerror="window.__xss=1"> literal');
      assert.equal(compat.xssRes.desc, 'keep-desc tip', 'existing aria-describedby preserved while #tip appended');
      assert.equal(compat.xssDescAfter, 'keep-desc', 'existing aria-describedby restored cleanly on hide');
      assert.equal(compat.xssImgCount, 0, 'tooltip never parses HTML');
      assert.equal(compat.xssFired, false, 'no script execution');
      return {
        escapedHoldHidden: escaped.held.hidden,
        resizedHoldHidden: resized.held.hidden,
        cancelThenEnterClicks: cancelEnterResult.afterFirstEnter.clicks,
        touchHold: { clicks: touchHold.clicks, text: touchHold.held.text },
        penHold: { clicks: penHold.clicks, text: penHold.held.text },
        compatOk: true,
      };
    });

    // 5b. Actual pinned v3.2.6.1 om-ui.js (from fb0aef1 when present in git): real no-data-tip .to-ic hold under 600 px
    //     and wide activation at 750 px.
    if (srv.hasV3261) {
      const compact3261 = await withPage(browser, origin, '/v3261/previews', [411, 793], { touch: true, label: 'v3261-previews-411' }, async (page, context) => {
        const cdp = await context.newCDPSession(page);
        const refresh = await mountTooltipRefresh(page);
        assert.equal(await refresh.getAttribute('data-tip'), null, 'v3.2.6.1 .to-ic Refresh carries no data-tip');
        const held = await trustedPress(page, cdp, TOOLTIP_REFRESH, { pointerType: 'touch', holdMs: 575, waitRelease: false, dismissNextTouch: true });
        assert.equal(held.trustedDown, true);
        assert.equal(held.held.hidden, false, 'v3.2.6.1 no-data-tip .to-ic opens #tip on trusted 575 ms hold under 600 px');
        assert.equal(held.held.text, 'Refresh');
        assert.equal(held.clicks, 0, 'v3.2.6.1 compact hold suppresses click');
        assert.equal(held.dismissedByNextTouch, true);
        return { text: held.held.text, clicks: held.clicks };
      });
      const wide3261 = await withPage(browser, origin, '/v3261/previews', [750, 665], { touch: true, label: 'v3261-previews-750' }, async (page, context) => {
        const cdp = await context.newCDPSession(page);
        const refresh = await mountTooltipRefresh(page);
        assert.equal(await refresh.getAttribute('data-tip'), null, 'v3.2.6.1 .to-ic Refresh carries no data-tip at 750 px');
        const pen = await trustedPress(page, cdp, TOOLTIP_REFRESH, { pointerType: 'pen', holdMs: 575 });
        assert.equal(pen.held.hidden, true);
        assert.equal(pen.clicks, 1, 'v3.2.6.1 wide Refresh activates on 575 ms pen press');
        return { penClicks: pen.clicks };
      });
      report.v3261 = { tested: true, commit: V3261_COMMIT, compact: compact3261, wide: wide3261 };
    } else {
      report.v3261 = { tested: false };
    }

    // 6. Template Browser (/browser): attributes + hover/focus/hold at wide (1440, 750) and compact (411) widths,
    //    quick-fill drawer controls, wrapped menu activity/waiting, and pending sign-in waits.
    srv.setWaits([]);
    report.clippedBarStatus = await withPage(browser, origin, '/browser', [1024, 768], { sockets: true, label: 'bar-status-1024' }, async page => {
      const text = 'Desktop connected since 15:58, with the current document open';
      const status = page.locator('.utb-status > span');
      await page.evaluate(fullText => {
        const scope = document.querySelector('[data-om-mount="browser"]');
        window.CESite.setStatus(scope, { subject: 'globe', status: fullText });
      }, text);
      await page.waitForFunction(fullText =>
        document.querySelector('.utb-status > span')?.getAttribute('data-tip') === fullText, text);
      assert.ok(await status.evaluate(el => el.scrollWidth > el.clientWidth + 1));
      const clippedTip = await hoverTip(page, status);
      assert.equal(clippedTip.hidden, false);
      assert.equal(clippedTip.text, text);

      await status.evaluate(span => {
        const scope = document.querySelector('[data-om-mount="browser"]');
        window.CESite.setStatus(scope, { subject: 'globe', status: span.textContent });
      });
      const redrawnTip = await tipState(page);
      assert.equal(redrawnTip.hidden, false, 'same-text status redraw keeps the open tooltip visible');
      assert.equal(redrawnTip.text, text);

      await page.setViewportSize({ width: 1600, height: 900 });
      await page.waitForFunction(() => {
        const span = document.querySelector('.utb-status > span');
        return span && span.getClientRects().length && span.scrollWidth <= span.clientWidth + 1
          && !span.hasAttribute('data-tip');
      });
      await page.mouse.move(0, 0);
      assert.equal((await hoverTip(page, status)).hidden, true);

      await page.setViewportSize({ width: 1024, height: 768 });
      await page.waitForFunction(fullText =>
        document.querySelector('.utb-status > span')?.getAttribute('data-tip') === fullText, text);
      await page.evaluate(() => {
        const scope = document.querySelector('[data-om-mount="browser"]');
        window.CESite.setStatus(scope, { subject: 'globe', status: 'Connected' });
      });
      assert.equal(await status.getAttribute('data-tip'), null);
      assert.equal((await hoverTip(page, status)).hidden, true);
      return { clipped: clippedTip.text, unclipped: true };
    });
    report.browserWide = await withPage(browser, origin, '/browser', [1440, 900], { sockets: true, label: 'browser-wide-1440' }, async page => {
      await page.waitForFunction(() => document.querySelector('#control-state-label')?.textContent.includes('Scout'));
      const init = await tipState(page);
      assert.equal(init.barTipCount, 0, 'template Browser must not render duplicate #bar-tip');
      assert.equal(init.count, 1, 'template Browser has exactly one .tip (#tip)');

      // Rendered attribute audit: zero native title on kit Browser bar, menu activity/waiting, and quick-fill drawer
      await page.locator('#control-more').click();
      await page.locator('#control-pop').waitFor({ state: 'visible' });
      const attrs = await page.evaluate(() => {
        const a = id => {
          const el = document.getElementById(id);
          return el ? { title: el.getAttribute('title'), tip: el.getAttribute('data-tip') } : null;
        };
        const waitLiTitles = [...document.querySelectorAll('#agent-waiting li')].map(li => li.getAttribute('title'));
        return {
          takeover: a('takeover'),
          controlMore: a('control-more'),
          zoomChip: a('zoom-chip'),
          passwordsOpen: a('passwords-open'),
          moreToggle: a('more-toggle'),
          kbdButton: a('kbd-button'),
          agentActivity: a('agent-activity'),
          agentWaiting: a('agent-waiting'),
          waitLiTitles,
        };
      });
      assert.deepEqual(attrs.takeover, { title: null, tip: 'Take control' }, '#takeover uses data-tip only (no native title)');
      assert.deepEqual(attrs.controlMore, { title: null, tip: 'More control actions' });
      assert.equal(attrs.zoomChip.title, null, '#zoom-chip has no native title');
      assert.ok(attrs.zoomChip.tip && attrs.zoomChip.tip.includes('Zoom'), '#zoom-chip uses data-tip');
      assert.deepEqual(attrs.passwordsOpen, { title: null, tip: null }, 'zero-wait #passwords-open has neither title nor data-tip');
      assert.deepEqual(attrs.moreToggle, { title: null, tip: null }, 'wide #more-toggle has neither title nor data-tip (#849)');
      assert.equal(attrs.kbdButton.title, null, '#kbd-button has no native title');
      assert.equal(attrs.agentActivity.title, null, 'wrapped #agent-activity in kit menu has no repeating native title');
      assert.equal(attrs.agentWaiting.title, null, 'wrapped #agent-waiting in kit menu has no repeating native title');
      assert.deepEqual(attrs.waitLiTitles, [null], 'wrapped #agent-waiting li has no repeating native title');
      await page.keyboard.press('Escape');
      await page.evaluate(() => document.activeElement?.blur?.());
      await page.mouse.move(5, 5);

      const cmHover = await hoverTip(page, page.locator('#control-more'));
      assert.equal(cmHover.visibleCount, 1);
      assert.equal(cmHover.text, 'More control actions');
      await page.mouse.move(5, 5);

      const tk = await hoverTip(page, page.locator('#takeover'));
      assert.equal(tk.visibleCount, 1);
      assert.equal(tk.text, 'Take control');
      await page.mouse.move(5, 5);

      assert.equal((await hoverTip(page, page.locator('#passwords-open'))).hidden, true, 'wide zero-wait #passwords-open stays hidden');
      assert.equal((await hoverTip(page, page.locator('#more-toggle'))).hidden, true, 'wide #more-toggle stays hidden');

      const cmFocus = await focusTip(page, page.locator('#control-more'));
      assert.equal(cmFocus.visibleCount, 1);
      assert.equal(cmFocus.text, 'More control actions');
      await page.keyboard.press('Escape');

      // Open Passwords quick-fill drawer and verify kit quick-fill buttons use data-tip only (no native title)
      await page.locator('#passwords-open').click();
      await page.locator('#pw-quick .panel-totp').first().waitFor({ state: 'visible' });
      const quickAttrs = await page.evaluate(() => {
        const totp = document.querySelector('#pw-quick .panel-totp');
        const code = totp?.querySelector('.panel-code');
        const btns = [...document.querySelectorAll('#pw-quick .panel-icon-button')];
        return {
          totp: { title: totp?.getAttribute('title'), tip: totp?.getAttribute('data-tip') },
          codeTitle: code?.getAttribute('title') ?? null,
          copyBtns: btns.map(b => ({ text: b.textContent.trim(), title: b.getAttribute('title'), tip: b.getAttribute('data-tip') })),
        };
      });
      assert.deepEqual(quickAttrs.totp, { title: null, tip: 'Copy code' }, 'kit quick-fill TOTP uses data-tip only');
      assert.equal(quickAttrs.codeTitle, null, 'kit quick-fill .panel-code has no native title');
      assert.deepEqual(quickAttrs.copyBtns, [
        { text: 'User', title: null, tip: 'Copy username' },
        { text: 'Pass', title: null, tip: 'Copy password' },
      ], 'kit quick-fill User/Pass buttons use data-tip only (no native title)');

      const userHover = await hoverTip(page, page.locator('#pw-quick .panel-icon-button').first());
      assert.equal(userHover.visibleCount, 1);
      assert.equal(userHover.text, 'Copy username');
      return { attrsOk: true, quickFillOk: true };
    });

    // Template Browser at 750x665 touch: wide #passwords-open activates on long touch & pen (no silent hold), #control-more holds
    report.browser = await withPage(browser, origin, '/browser', [750, 665], { touch: true, sockets: true, label: 'browser-touch-750' }, async (page, context) => {
      await page.waitForFunction(() => document.querySelector('#control-state-label')?.textContent.includes('Scout'));
      const cdp = await context.newCDPSession(page);

      const treeLoaded = page.waitForResponse(response =>
        new URL(response.url()).pathname === '/api/pm/tree' && response.ok());
      const pwPen = await trustedPress(page, cdp, '#passwords-open', { pointerType: 'pen', holdMs: 575 });
      assert.equal(pwPen.held.hidden, true, 'wide #passwords-open must not open tooltip on 575 ms pen press');
      assert.equal(pwPen.clicks, 1, 'wide #passwords-open must activate on 575 ms pen press');
      await page.locator('#passwords-drawer').waitFor({ state: 'visible' });
      await treeLoaded;
      await page.locator('#pw-quick .panel-totp').first().waitFor({ state: 'visible' });
      await page.keyboard.press('Escape');
      await page.locator('#passwords-drawer').waitFor({ state: 'hidden' });

      const held = await trustedPress(page, cdp, '#control-more', { pointerType: 'touch', holdMs: 575, waitRelease: false, dismissNextTouch: true });
      assert.equal(held.midHidden, true, '#control-more touch hold waits 500 ms');
      assert.equal(held.held.hidden, false, '#control-more shows tooltip on touch hold at 750px');
      assert.equal(held.held.text, 'More control actions');
      assert.equal(held.held.visibleCount, 1, 'single #tip renderer on touch hold');
      assert.equal(held.clicks, 0, 'following click suppressed after #control-more touch hold');
      assert.equal(held.dismissedByNextTouch, true, 'next touch dismisses #control-more tooltip');
      assert.equal(await page.locator('#control-pop').isHidden(), true, 'touch hold must not open #control-pop');
      return { singleRenderer: true, controlMoreTouchHold: held.held.text, widePasswordsPenClicks: pwPen.clicks };
    });

    // Template Browser at 411x793 compact + pending waits: #849 dynamic compact #more-toggle data-tip + pending waits data-tip
    srv.setWaits([
      { id: 'w1', state: 'pending', service_label: 'GitHub', kind: 'code' },
      { id: 'w2', state: 'pending', service_label: 'Cloudflare', kind: 'approval' },
    ]);
    report.browserCompact = await withPage(browser, origin, '/browser', [411, 793], { touch: true, sockets: true, label: 'browser-compact-411' }, async (page, context) => {
      await page.waitForFunction(() => document.querySelector('#passwords-badge')?.textContent === '2 sign-ins');
      const cdp = await context.newCDPSession(page);
      const compactAttrs = await page.evaluate(() => ({
        more: { title: document.getElementById('more-toggle')?.getAttribute('title'), tip: document.getElementById('more-toggle')?.getAttribute('data-tip') },
        pw: { title: document.getElementById('passwords-open')?.getAttribute('title'), tip: document.getElementById('passwords-open')?.getAttribute('data-tip') },
        tk: { title: document.getElementById('takeover')?.getAttribute('title'), tip: document.getElementById('takeover')?.getAttribute('data-tip') },
      }));
      assert.deepEqual(compactAttrs.more, { title: null, tip: 'More' }, 'compact icon-only #more-toggle retains #849 dynamic data-tip with no title');
      assert.deepEqual(compactAttrs.pw, { title: null, tip: 'Passwords drawer, 2 sign-ins' }, 'pending waits #passwords-open uses data-tip only (no title)');
      assert.deepEqual(compactAttrs.tk, { title: null, tip: 'Take control' }, 'compact #takeover uses data-tip only (no title)');

      const moreHold = await trustedPress(page, cdp, '#more-toggle', { pointerType: 'touch', holdMs: 575, waitRelease: false, dismissNextTouch: true });
      assert.equal(moreHold.held.hidden, false, 'compact #more-toggle opens #tip on trusted touch hold');
      assert.equal(moreHold.held.text, 'More');
      assert.equal(moreHold.clicks, 0, 'compact #more-toggle hold suppresses click');
      assert.equal(await page.locator('#more-menu').isHidden(), true, 'compact #more-toggle hold must not open #more-menu');

      const pwFocus = await focusTip(page, page.locator('#passwords-open'));
      assert.equal(pwFocus.hidden, false);
      assert.equal(pwFocus.text, 'Passwords drawer, 2 sign-ins');
      await page.keyboard.press('Escape');
      return { moreHoldText: moreHold.held.text, waitsTip: pwFocus.text };
    });

    console.log(JSON.stringify(report, null, 2));
  } finally {
    if (workboardTabs) console.error('Workboard tabs: close Chromium');
    await browser.close();
    if (workboardTabs) console.error('Workboard tabs: close fixture server');
    server.closeAllConnections?.();
    server.close();
  }
}

run().catch(err => {
  console.error(err);
  process.exit(1);
});
