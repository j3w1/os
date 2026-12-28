// Shared offline Chromium/Playwright discovery, trusted-environment fixture gating (R5),
// fixture-specific clocks, and local test server for the UI checkers (#773, #780, #794, #814, #819).
// Zero external checkouts: Playwright modules come from OM Browser's installed engine tree.
// The existing ?fixture=v3.2.1 protocol token is kept for caller compatibility and serves
// the pinned v3.2.6 fixtures, index, reference frames, and Agent Map layout numbers.
import { execFileSync } from 'node:child_process';
import { existsSync, readFileSync, statSync } from 'node:fs';
import { createServer } from 'node:http';
import { createRequire } from 'node:module';
import { homedir } from 'node:os';
import { dirname, extname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { compactFrameProbe } from './compact-layout.mjs';

export const HERE = dirname(fileURLToPath(import.meta.url));
export const REPO_ROOT = resolve(HERE, '..', '..');
export const STATIC_DIR = join(REPO_ROOT, 'kit', 'browser', 'ui', 'static');
export const RENOVATION_DIR = join(REPO_ROOT, 'kit', 'browser', 'ui', 'pages', 'renovation');
export const CARRIED_AGENT_MAP = join(STATIC_DIR, 'om-agent-map.js');
export const FIXTURES_DIR = join(REPO_ROOT, 'tests', 'fixtures', 'ui-v3');
export const THEME_TOKENS_PATH = join(REPO_ROOT, 'vendor', 'j3w1-theme', 'exports', 'tokens.css');
export const REGISTRY_PATH = join(REPO_ROOT, 'kit', 'lib', 'omctl', 'registry.py');

export const FIXTURE_VERSION = 'v3.2.1';
export const FIXTURE_ENV_VAR = 'OM_UI_V3_FIXTURE_MODE';
export const TRUSTED_FIXTURE_MODES = Object.freeze(new Set(['test', 'dev-preview']));
export const FIXTURE_CLOCK = Object.freeze({
  display: '16:18',
  label: 'Thu 3 Dec 16:18',
  timezone: 'Asia/Shanghai',
  iso: '2026-12-03T16:18:00+08:00',
  epochMs: Date.parse('2026-12-03T16:18:00+08:00'),
});
export const ASSERTED_SCREENS = Object.freeze(['390x844', '411x793', '750x665', '1440x900']);
/** Every screen size and fleet the Agent Map is drawn at for the checks of our own page. */
export const AGENT_MAP_CASES = Object.freeze([
  [390, 844], [411, 793], [750, 665], [768, 1024], [1024, 768], [1440, 900], [1920, 1080], [2560, 1440], [3440, 1440],
].flatMap(screen => [6, 17, 40, 60, 80].map(agents => Object.freeze({ screen, agents }))));
export const LOOPBACK_HOSTS = Object.freeze(new Set(['127.0.0.1', 'localhost', '::1', '[::1]']));

// Supply the pinned frame's badges through the same Workboard fields as live pages.
export function workTabParityBoard({ previews = 0 } = {}) {
  return {
    work: Array.from({ length: 29 }, (_, i) => ({ id: `work-${i}`, status: 'working' })),
    agents: Array.from({ length: 8 }, (_, i) => ({ node: `agent-${i}`, status: 'working' })),
    steps: Array.from({ length: 2 }, (_, i) => ({
      id: `step-${i}`, title: 'Fixture step', status: 'open',
      parts: [{ kind: 'instruction', text: 'Check the tab.' }],
    })),
    build: [{
      needs_you: { coverage: 'complete', cards: [] },
      shipped_14d: [{ date: FIXTURE_CLOCK.iso.slice(0, 10), dev: 7, train: 0 }],
      usage: { providers: [{ provider: 'claude', used_percent: 41 }] },
      system_count: 1,
      previews_count: previews,
    }],
  };
}

export function isRegularFile(filePath) {
  try {
    return statSync(filePath).isFile();
  } catch {
    return false;
  }
}

/**
 * L3 guard: repo checker URL modes must only ever talk to a local loopback origin.
 * Rejects non-loopback or non-HTTP(S) URLs before any network or browser IO.
 */
export function assertLoopbackUrl(rawUrl, label = 'URL') {
  let parsed;
  try {
    parsed = new URL(String(rawUrl));
  } catch {
    throw new Error(`Invalid ${label}: "${rawUrl}"`);
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    throw new Error(`Refused non-HTTP(S) ${label}: "${rawUrl}"`);
  }
  if (parsed.username || parsed.password) {
    throw new Error(`Refused ${label} with embedded credentials`);
  }
  const host = parsed.hostname.toLowerCase();
  if (!LOOPBACK_HOSTS.has(host)) {
    throw new Error(`Refused non-loopback ${label} origin "${parsed.origin}" (loopback only per L3)`);
  }
  return parsed;
}

/**
 * L3 guard: verify rawUrl is a valid loopback HTTP(S) URL matching allowedOrigin.
 */
export function assertSameLoopbackOrigin(rawUrl, allowedOrigin, label = 'URL') {
  const expected = assertLoopbackUrl(allowedOrigin, 'allowed origin');
  const parsed = assertLoopbackUrl(rawUrl, label);
  if (parsed.origin !== expected.origin) {
    throw new Error(`Refused cross-origin ${label} "${parsed.origin}" (allowed "${expected.origin}")`);
  }
  return parsed;
}

/**
 * Node fetch restricted strictly to one loopback origin, refusing every 3xx redirect (L3).
 */
export async function fetchSameOriginBytes(rawUrl, allowedOrigin) {
  const current = assertSameLoopbackOrigin(rawUrl, allowedOrigin, 'target URL');
  const res = await fetch(current.href, { redirect: 'manual' });
  if (res.status >= 300 && res.status < 400) {
    const loc = res.headers.get('location');
    throw new Error(
      `Refused HTTP ${res.status} redirect from "${current.href}"${loc ? ` to "${loc}"` : ''} (redirects disabled per L3)`,
    );
  }
  if (!res.ok) {
    throw new Error(`HTTP ${res.status} fetching ${current.href}`);
  }
  return Buffer.from(await res.arrayBuffer());
}

export async function fetchSameOriginText(rawUrl, allowedOrigin) {
  return (await fetchSameOriginBytes(rawUrl, allowedOrigin)).toString('utf8');
}

/**
 * Browser context route guard enforcing strict same-origin loopback requests with redirects
 * disabled (L3): every 3xx response is aborted before route.fulfill, and every WebSocket
 * connection is refused at the context level without connecting to any server.
 * When allowedOrigin is null (explicit file:// deck mode), all HTTP(S) requests are aborted.
 */
export async function installSameOriginRouteGuard(context, allowedOrigin, { onViolation = null } = {}) {
  if (allowedOrigin !== null) {
    assertLoopbackUrl(allowedOrigin, 'allowed origin');
  }
  await context.routeWebSocket(() => true, async ws => {
    const wsUrl = ws.url();
    onViolation?.(`blocked WebSocket request: ${wsUrl} (WebSockets disabled per L3)`);
    await ws.close({ code: 1008, reason: 'WebSockets disabled per L3' }).catch(() => {});
  });
  await context.route('**/*', async route => {
    const reqUrl = route.request().url();
    if (/^(data|blob|about):/i.test(reqUrl)) return route.continue();
    if (allowedOrigin === null) {
      if (/^file:/i.test(reqUrl)) return route.continue();
      onViolation?.(`blocked non-file request in deck mode: ${reqUrl}`);
      return route.abort('blockedbyclient');
    }
    let parsed;
    try {
      parsed = new URL(reqUrl);
    } catch {
      onViolation?.(`blocked malformed request URL: ${reqUrl}`);
      return route.abort('blockedbyclient');
    }
    if (parsed.username || parsed.password
        || (parsed.protocol !== 'http:' && parsed.protocol !== 'https:')
        || !LOOPBACK_HOSTS.has(parsed.hostname.toLowerCase())
        || parsed.origin !== allowedOrigin) {
      onViolation?.(`blocked non-same-origin request: ${reqUrl} (allowed ${allowedOrigin})`);
      return route.abort('blockedbyclient');
    }
    let resp;
    try {
      resp = await route.fetch({ maxRedirects: 0 });
      if (resp.status() >= 300 && resp.status() < 400) {
        const loc = resp.headers().location || '';
        onViolation?.(
          `blocked HTTP ${resp.status()} redirect: ${reqUrl}${loc ? ` -> ${loc}` : ''} (redirects disabled per L3)`,
        );
        await resp.dispose?.().catch(() => {});
        return route.abort('blockedbyclient');
      }
    } catch (err) {
      onViolation?.(`request transport failed: ${reqUrl} (${String(err?.message || err).split('\n')[0]})`);
      return route.abort('failed');
    }
    try {
      await route.fulfill({ response: resp });
    } catch (err) {
      if (err?.message !== 'route.fulfill: Fetch response has been disposed') throw err;
      // Worker and early navigation requests can lack a frame.
      let page;
      try { page = route.request().frame().page(); } catch { throw err; }
      // Context.close disposes response bodies before it closes the pages.
      if (!page.isClosed() && context.isClosed()) {
        try { await page.waitForEvent('close'); } catch { throw err; }
      }
      if (!page.isClosed()) throw err;
    }
  });
}

/**
 * Keep Chromium offline, including dedicated workers which bypass document WebSocket routing.
 * The HTTP guard fulfills allowed requests through Playwright's Node-side API client.
 */
export async function createGuardedContext(browser, allowedOrigin, contextOptions = {}, { onViolation = null } = {}) {
  if (allowedOrigin !== null) {
    assertLoopbackUrl(allowedOrigin, 'allowed origin');
  }
  const ctx = await browser.newContext({
    ...contextOptions,
    offline: true,
    serviceWorkers: 'block',
  });
  await installSameOriginRouteGuard(ctx, allowedOrigin, { onViolation });
  return ctx;
}

/**
 * SEAL R1: attach uncaught pageerror, console.error, failed request, and HTTP >= 400 asset
 * listeners before navigation so no harness page can pass with silent errors or broken assets.
 */
export function attachPageDiagnostics(page, { originViolations = [], ignoreConsole = () => false,
  ignoreResponse = () => false } = {}) {
  const diag = {
    pageErrors: [],
    consoleErrors: [],
    failedAssets: [],
    originViolations,
    all() {
      return [
        ...diag.pageErrors.map(e => `pageerror: ${e}`),
        ...diag.consoleErrors.map(e => `console.error: ${e}`),
        ...diag.failedAssets.map(e => `asset: ${e}`),
        ...diag.originViolations.map(e => `origin: ${e}`),
      ];
    },
    counts() {
      return {
        pageErrors: diag.pageErrors.length,
        consoleErrors: diag.consoleErrors.length,
        failedAssets: diag.failedAssets.length,
        originViolations: diag.originViolations.length,
      };
    },
  };
  page.on('pageerror', e => diag.pageErrors.push(String(e?.message || e)));
  page.on('console', m => {
    if (m.type() === 'error' && !ignoreConsole(m)) diag.consoleErrors.push(m.text());
  });
  page.on('requestfailed', req => {
    const reason = req.failure()?.errorText || 'failed';
    diag.failedAssets.push(`${req.method()} ${req.url()} (${reason})`);
  });
  page.on('response', res => {
    if (res.status() >= 400 && !ignoreResponse(res)) {
      diag.failedAssets.push(`HTTP ${res.status()} ${res.url()}`);
    }
  });
  return diag;
}

export function resolveEngineModulesDir(env = process.env) {
  const candidates = [
    env.MODULES,
    env.OM_BROWSER_ENGINE_MODULES,
    join(homedir(), '.npm-global', 'om-browser-engine', 'current', 'node_modules'),
  ].filter(Boolean);
  for (const dir of candidates) {
    if (existsSync(join(dir, 'playwright-core'))) return dir;
    if (existsSync(join(dir, 'node_modules', 'playwright-core'))) return join(dir, 'node_modules');
  }
  throw new Error(
    'playwright-core not found in OM Browser engine modules (set MODULES or OM_BROWSER_ENGINE_MODULES)',
  );
}

export function loadPlaywright(env = process.env) {
  const modulesDir = resolveEngineModulesDir(env);
  const req = createRequire(import.meta.url);
  return req(join(modulesDir, 'playwright-core'));
}

export function chromiumExecutable(env = process.env) {
  return env.CHROMIUM || '/usr/lib/chromium/chromium';
}

export async function waitForPageReady(page, { timeout = 15000 } = {}) {
  await page.evaluate(() => document.fonts.ready);
  await page.waitForFunction(
    () => !document.documentElement.hasAttribute('data-expect-ready')
      || document.documentElement.dataset.ready === '1',
    null,
    { timeout },
  );
  await page.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))));
  if (await page.locator('[data-page-root] > .page, body.page-viewer').count()) {
    await assertInformativeTooltips(page);
  }
}

export async function assertInformativeTooltips(page) {
  const repeats = await page.evaluate(() => {
    const normalize = text => (text ?? '').replace(/\s+/g, ' ').trim().toLowerCase();
    const problems = [];
    for (const element of document.querySelectorAll('[title], [data-tip], [aria-describedby]')) {
      if (!element.checkVisibility({ checkVisibilityCSS: true, checkOpacity: true })) continue;
      const label = normalize(element.innerText);
      if (!label) continue;
      const ids = (element.getAttribute('aria-describedby') ?? '').trim().split(/\s+/);
      const description = ids.map(id => document.getElementById(id)?.textContent ?? '').join(' ');
      for (const [attribute, tooltip] of [
        ['title', element.getAttribute('title')], ['data-tip', element.getAttribute('data-tip')],
        ['aria-describedby', description],
      ]) {
        if (normalize(tooltip) !== label) continue;
        // Designer-owned exception from the byte-pinned om-ui.js btnIc .btn.to-ic branch.
        if (attribute === 'data-tip' && tooltip === 'Refresh' && label === 'refresh'
            && /^\/previews(?:\/[^/]+)?\/?$/.test(location.pathname)
            && element.matches('button.btn.to-ic[data-prev-refresh][aria-label="Refresh"]')
            && element.querySelector(':scope > .lbl')?.innerText === 'Refresh') continue;
        // D92 and v3.2.14 Machine Care: the pinned kit exposes the full label only when clipped.
        if (attribute === 'data-tip'
            && element.matches('.utb-status > span, [data-mem-row] .mn')
            && getComputedStyle(element).textOverflow === 'ellipsis'
            && element.scrollWidth > element.clientWidth + 1) continue;
        const name = element.id ? '#' + element.id : element.localName;
        problems.push(`${name} ${attribute} repeats ${JSON.stringify(label)}`);
      }
    }
    return problems;
  });
  if (repeats.length) throw new Error(`${page.url()} repeated Workboard tooltips\n${repeats.join('\n')}`);
}

export async function movePointerOffPage(page) {
  // Leave the pointer off the served page without injecting styles under its CSP.
  await page.mouse.move(-1, -1);
  await page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))));
}

export async function assertReleaseSeriesColours(page, chartId) {
  await page.locator(`[data-fluid-chart="${chartId}"]`).evaluate(chart => {
    // j3w1, Dec 25: two colours, shipped (s1) and still awaiting publication (s3), named in the legend and in the table.
    const colour = element => getComputedStyle(element).backgroundColor;
    for (const [cls, name, rgb] of [['s1', 'shipped', 'rgb(247, 63, 53)'], ['s3', 'awaiting publication', 'rgb(189, 120, 125)']]) {
      const bars = [...chart.querySelectorAll(`.fbar-seg.${cls}`)];
      const swatches = [...chart.querySelectorAll(`.ch-sw.${cls}`)];
      const places = ['.fchart-legend', 'table'].map(place => swatches.filter(swatch => swatch.closest(place)).length);
      if (!bars.length || places.join() !== '1,1') throw new Error(`chart: ${name} needs bars, one legend and one table swatch`);
      if (![...chart.querySelectorAll('.fchart-leg-i')].some(item => item.textContent.trim() === name)) throw new Error(`chart: legend does not name ${name}`);
      if ([...bars, ...swatches].some(element => colour(element) !== rgb)) throw new Error(`chart: incorrect colour for ${name}`);
    }
    const marks = [...chart.querySelectorAll('.ship-edge-mark')];
    if (!marks.length || marks.some(mark => mark.getBoundingClientRect().height !== 2 || mark.getBoundingClientRect().width < 8
        || colour(mark) !== 'rgb(255, 162, 167)')) throw new Error('chart: the legend names edge installs, but their lines are not drawn');
  });
}

export function fixtureGateStatus(env = process.env) {
  const mode = String(env?.[FIXTURE_ENV_VAR] || '').trim();
  const allowed = TRUSTED_FIXTURE_MODES.has(mode);
  return { allowed, mode: allowed ? mode : null };
}

export function resolveFixtureSwitch(rawUrl, env = process.env, options = {}) {
  const parsed = new URL(rawUrl, 'http://127.0.0.1');
  if (!parsed.searchParams.has('fixture')) {
    return { requested: false, allowed: false, enabled: false, status: 200 };
  }
  const version = FIXTURE_VERSION;
  return requireFixtureOptIn(parsed, env, { ...options, version });
}

/**
 * Fixture endpoints require trusted server mode and one exact, endpoint-specific fixture token.
 * Missing queries are rejected (403 in untrusted mode, 400 in trusted mode).
 */
export function requireFixtureOptIn(rawUrl, env = process.env, {
  fixturesDir = FIXTURES_DIR,
  version = FIXTURE_VERSION,
} = {}) {
  const parsed = new URL(rawUrl, 'http://127.0.0.1');
  const values = parsed.searchParams.getAll('fixture');
  const gate = fixtureGateStatus(env);
  const refused = (status, error) => ({
    requested: values.length > 0, allowed: false, enabled: false, status, error,
  });
  if (!gate.allowed) {
    return refused(403, 'fixture switch is refused outside the local test server and dev previews');
  }
  try {
    assertLoopbackUrl(parsed, 'fixture URL');
  } catch (error) {
    return refused(403, error.message);
  }
  if (!values.length) return refused(400, `missing fixture query (expected fixture=${version})`);
  if (values.length !== 1 || values[0] !== version) {
    return refused(400, `unsupported fixture version "${values.join(',')}" (expected ${version})`);
  }
  const fixturesPath = join(fixturesDir, 'fixtures.json');
  const clock = FIXTURE_CLOCK;
  return { requested: true, allowed: true, enabled: true, status: 200, mode: gate.mode, version, clock, fixturesPath };
}

export function frozenClockScript(clock = FIXTURE_CLOCK) {
  return `(() => {
    const FIXED = ${clock.epochMs};
    const RealDate = Date;
    const FrozenDate = new Proxy(RealDate, {
      construct(target, args) { return new target(...(args.length ? args : [FIXED])); },
      apply() { return new RealDate(FIXED).toString(); },
      get(target, prop, receiver) {
        if (prop === 'now') return () => FIXED;
        return Reflect.get(target, prop, receiver);
      },
    });
    window.Date = FrozenDate;
    window.__OM_FIXTURE_CLOCK = ${JSON.stringify(clock)};
  })();`;
}

const MIME = {
  '.css': 'text/css; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.mjs': 'text/javascript; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.svg': 'image/svg+xml; charset=utf-8',
  '.png': 'image/png',
  '.woff2': 'font/woff2',
  '.html': 'text/html; charset=utf-8',
};

function kitSpecimenHtml(
  fixturesJson,
  iconsSvg,
  {
    injectConsoleError = false,
    injectMissingAsset = false,
    injectWebSocketUrl = null,
  } = {},
) {
  const missingAssetTag = injectMissingAsset
    ? '<link rel="stylesheet" href="/static/does-not-exist-r1-probe.css">'
    : '';
  const consoleErrScript = injectConsoleError
    ? '<script>console.error("SEAL R1 injected console error probe");</script>'
    : '';
  const wsProbeScript = injectWebSocketUrl
    ? `<script>window.__ceWsProbeDone = new Promise(res => { try { const ws = new WebSocket(${JSON.stringify(injectWebSocketUrl)}); ws.onopen = () => res('open'); ws.onclose = () => res('close'); ws.onerror = () => res('error'); } catch { res('throw'); } });</script>`
    : '';
  return `<!DOCTYPE html>
<html lang="en" data-expect-ready="1">
<head>
<meta charset="utf-8">
<meta name="om-deployment" content='{"timeZone":"Asia/Shanghai","dev":"forge","edge":"ce-edge","workstations":["laptop-1","laptop-2"],"owner":"j3w1","githubUser":"j3w1"}'>
<title>OS UI ${FIXTURE_VERSION} Fixture Harness</title>
<link rel="stylesheet" href="/static/om-font.css">
<link rel="stylesheet" href="/static/om-ui.css">
${missingAssetTag}
<style>
  html, body { margin: 0; padding: 0; background: #000000; color: var(--text); color-scheme: dark; }
  #app { display: flex; flex-direction: column; gap: 24px; padding: 16px; }
  figure[data-frame] { margin: 0; }
  .kit-row { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
  .kit-stack { display: flex; flex-direction: column; gap: 12px; padding: 12px; }
</style>
<script>${frozenClockScript()}</script>
${consoleErrScript}
${wsProbeScript}
</head>
<body>
${iconsSvg}
<main id="app"></main>
<div id="am-fit-host" style="position:absolute;left:-99999px;top:0"></div>
<script src="/static/om-ui.js"></script>
<script src="/static/om-agent-map.js"></script>
<script>
(() => {
  const C = window.CEUI;
  C.useSink(markup => { const holder = document.createElement('template'); holder.innerHTML = markup; return holder.content; });
  const A = window.CEAM;
  const FX = ${fixturesJson};
  C.DEFAULTS.working = 8;

  const amLegendHtml = () => {
    const row = (g, cls, txt) => '<span class="am-lg-item"><i class="sg ' + cls + ' g-' + g + '" aria-hidden="true"></i>' + txt + '</span>';
    return '<section class="panel am-legend" aria-label="Legend"><div class="panel-hd"><span class="hd-l">Legend</span></div><div class="panel-body kit-row">'
      + row('working', 't-info', 'working')
      + row('review', 't-review', 'in review')
      + row('ok', 't-ok', 'finished')
      + row('danger', 't-danger', 'failed')
      + row('warn', 't-warn', 'waiting on j3w1')
      + row('neutral', 't-neutral', 'idle')
      + row('queued', 't-neutral', 'queued')
      + row('unknown', 't-neutral', 'state not reported')
      + '<span class="am-lg-item"><span class="pk" style="background:#ffa2a7;display:inline-block;width:10px;height:3px"></span>dispatch</span>'
      + row('absent', 't-warn', 'Recorded running · tab absent')
      + '</div></section>';
  };

  const amLogRowHtml = (M, r) => {
    const n = M && M.byId.get(r[1]);
    const g = n ? (A.AM_ROLES[n.role] || ['', ''])[1] : '';
    return '<div class="am-log-row"><span class="lt">' + C.esc(r[0]) + '</span><b>' + (g ? C.rm(g) + ' ' : '') + C.esc(n ? n.title : r[1]) + '</b><span class="lk k-' + C.esc(r[2]) + '">' + C.esc(r[2]) + ' ' + C.esc(r[3]) + '</span><span class="lm">' + C.esc(r[4]) + '</span></div>';
  };

  const amLogHtml = (M) => {
    const rows = FX.agentLog.slice(0, 6).map(r => amLogRowHtml(M, r)).join('');
    return '<section class="panel am-session-log" data-am-log aria-label="Session log"><div class="panel-hd"><span class="hd-l">Session log</span><span class="hd-r"><span class="live-dot"></span>from Orca comms</span></div>' + rows + '</section>';
  };

  const kitBody = (idPrefix, touch) => {
    const openCal = C.datePicker({ id: idPrefix + '-d-open', label: 'Open', value: '2026-12-03', open: true });
    const dAll = C.datePicker({ id: idPrefix + '-d-all', label: 'All', value: '' });
    const dChosen = C.datePicker({ id: idPrefix + '-d-ch', label: 'Chosen', value: '2026-12-02' });
    const dInv = C.datePicker({ id: idPrefix + '-d-inv', label: 'Invalid', value: '', typed: 'bad', invalid: 'Use Mon D' });
    const dDis = C.datePicker({ id: idPrefix + '-d-dis', label: 'Disabled', value: '2026-12-03', disabled: true });
    const sel = C.tSelect({ id: idPrefix + '-sel', label: 'Project', options: [['All projects', 7], ['pod', 2], ['os', 5]], value: 'All projects' });
    const selOpen = C.tSelect({ id: idPrefix + '-sel-open', label: 'Project open', options: [['All projects', 7], ['pod', 2], ['os', 5]], value: 'All projects', open: true });
    const chart = C.barChart({
      id: idPrefix + '-shipped',
      caption: 'Shipped per day',
      colHead: 'day',
      ticks: [0, 3, 6],
      gut: 76,
      gutN: 62,
      withTable: true,
      cols: [{ label: 'Dec 1', full: 'Dec 1' }, { label: 'Dec 2', full: 'Dec 2' }, { label: 'Dec 3', full: 'Dec 3', today: true }],
      series: [{ name: 'train', cls: 's2' }, { name: 'shipped', cls: 's1' }],
      rows: [[2, 1], [3, 2], [4, 2]],
    });
    const latM = C.latMeter({ state: 'live', live: false, link: 'fold' });
    const latS = C.latStrip({ state: 'live', live: false, id: idPrefix + '-lat-sheet', link: 'fold' });
    const latC = C.latChip({ link: 'laptop-1', live: false });
    const listRowBtn = C.listRow({
      title: 'Review fixture gate',
      meta: ['os · 12m'],
      ends: ['16:18', C.raw(C.st('review', 'in review'))],
    });
    const menu = '<div class="menu" role="menu" style="position:static;width:max-content">'
      + '<a href="#detail" class="menu-item" role="menuitem"><span>Open detail</span></a>'
      + '<a href="#all" class="menu-item" role="menuitem"><span>Show all</span><span class="mc">12</span></a>'
      + '</div>';
    return '<div class="page">'
      + C.topBar({ subject: 'work', short: '8 working', long: 'Dashboard · 8 working', status: 'snapshot 16:18', tone: 'ok' })
      + C.wbTabs('work', { agents: 8 })
      + '<div class="dash kit-stack">'
      + '<nav class="crumbs" aria-label="Breadcrumb"><a href="#work">Work</a><span>/</span><b>Step 750</b></nav>'
      + '<div class="kit-row">'
      + '<button type="button" class="btn">Default</button>'
      + '<button type="button" class="btn pri">Primary</button>'
      + '<button type="button" class="btn sm">Small</button>'
      + '<button type="button" class="btn ibtn" aria-label="Close">' + C.ic('close') + '</button>'
      + '<button type="button" class="brand-btn" data-identity="telegram">' + C.ic('send') + '<span>Telegram</span></button>'
      + '<span class="chip">Filter</span>'
      + '<span class="seg" role="radiogroup" aria-label="View"><button type="button" role="radio" aria-checked="true">Auto</button><button type="button" role="radio" aria-checked="false">Less</button></span>'
      + '<button type="button" class="qh-ctl" data-qh-toggle aria-expanded="false" aria-controls="queue-holds"><span class="qh-tri" aria-hidden="true"></span><span>3 paused</span></button>'
      + '</div>'
      + '<div class="code-row">'
      + '<input class="inp" value="750-1234" aria-label="Verification code">'
      + '<button type="button" class="btn pri">Submit</button>'
      + '</div>'
      + '<div class="code-row">'
      + '<input class="inp" value="http://127.0.0.1:8080" aria-label="App address">'
      + '<button type="button" class="btn">Open</button>'
      + '</div>'
      + '<div class="kit-row">'
      + '<input class="inp" value="search text" aria-label="Search">'
      + '<label class="sw"><input type="checkbox" checked><span class="sw-track"></span><span>Auto</span></label>'
      + '<label class="cbx"><input type="checkbox" checked><span>Include archived</span></label>'
      + sel
      + C.versionRow(false)
      + '</div>'
      + '<div class="kit-row">'
      + C.st('working', 'working')
      + C.st('review', 'in review')
      + C.st('ok', 'finished')
      + C.st('danger', 'failed')
      + C.st('warn', 'waiting on j3w1')
      + C.st('neutral', 'idle')
      + C.st('queued', 'queued')
      + C.st('info', 'not merged')
      + C.st('loading', 'loading')
      + C.st('unknown', 'state not reported')
      + C.badge('review', 'in review')
      + C.badge('ok', 'finished')
      + '<span class="tl-key"><i class="tl-seg k-review"></i>in review</span>'
      + '<span>A badge holds the state only.</span>'
      + C.gitSym('unmerged', 'not merged')
      + C.gitSym('merge', 'merged')
      + C.kindInline('send', 'Command')
      + '</div>'
      + '<div class="kit-row" data-d32-group="kit-warn">'
      + '<span class="t-warn">waiting on j3w1</span><span>16:18</span>'
      + '</div>'
      + '<div class="kit-row" style="align-items:flex-start;padding-bottom:160px">'
      + selOpen
      + '</div>'
      + '<div class="kit-row" style="align-items:flex-start;padding-bottom:360px">'
      + dAll + dChosen + dInv + dDis + openCal
      + '</div>'
      + '<div class="kit-row">'
      + menu
      + '<span class="tip static" role="tooltip">Open detail</span>'
      + '<details class="disc" open><summary>More detail</summary><div><code class="part-cmd-code">sudo omctl host update apply --orca</code></div></details>'
      + '<div class="toast">Saved snapshot</div>'
      + '<div class="alert">Offline peer note</div>'
      + '<div class="empty">' + C.ic('contact') + C.ic('chat') + C.ic('card') + C.ic('screen') + '<span>No items</span></div>'
      + '</div>'
      + '<section class="panel" data-task-brief><div class="panel-hd"><span class="hd-l">This task so far</span><span class="hd-r"><a href="#task">Task page</a></span></div>'
      + '<ul class="lrow-list"><li>' + listRowBtn + '</li></ul></section>'
      + '<div class="panel"><div class="panel-hd"><span class="hd-l">Waiting on j3w1</span></div>'
      + '<div class="wait-band-h">'
      + '<div class="wait-card"><div class="wait-card-top"><span>os</span><span>16:18</span></div><div class="wait-card-title">Approve release</div><div class="wait-card-meta">Single line note</div><button type="button" class="wait-act">Open step</button></div>'
      + '<div class="wait-card"><div class="wait-card-top"><span>pod</span><span>16:15</span></div><div class="wait-card-title">Review fixture gate</div><div class="wait-card-meta">Slightly longer summary text to verify shared baseline alignment across cards</div><button type="button" class="wait-act">Open step</button></div>'
      + '</div></div>'
      + '<div data-check-pair="kit-panels" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,300px),1fr));gap:12px">'
      + '<div class="panel"><div class="panel-hd"><span class="hd-l">Left panel</span></div><div class="panel-body"><div class="data-row">Balanced pair left</div></div></div>'
      + '<div class="panel"><div class="panel-hd"><span class="hd-l">Right panel</span></div><div class="panel-body"><div class="data-row">Balanced pair right</div></div></div>'
      + '</div>'
      + '<div class="panel"><div class="panel-hd"><span class="hd-l">Shipped per day</span></div><div class="panel-body">' + chart + '</div></div>'
      + '<div class="panel"><div class="panel-hd"><span class="hd-l">Review mix</span></div><div class="panel-body">'
      + C.stackBar({ label: 'Review mix', unit: 'items', parts: [{ name: 'finished', n: 3, tone: 'ok' }, { name: 'in review', n: 2, tone: 'review' }, { name: 'open', n: 1, tone: 'neutral' }] })
      + '</div></div>'
      + '<div class="t-scroll" tabindex="0" role="region" aria-label="Scroll sample" style="max-height:80px;overflow:auto"><div class="data-row">most unmerged commits first</div></div>'
      + '<div class="kit-row">' + latS + latC + '</div>'
      + '<div id="' + idPrefix + '-lat-sheet">' + latM + '</div>'
      + '</div></div>';
  };

  const app = document.getElementById('app');
  const mapCfg17h = { set: '17h', sel: null, signals: [FX.agentSignals.dispatch], detail: null, hb: 680, H: 900, chrome: 88, touch: false, live: false, uid: 1 };
  const mapCfg40 = { set: '40', sel: null, signals: [FX.agentSignals.dispatch], detail: null, hb: 680, H: 900, chrome: 88, touch: false, live: false, uid: 2 };
  const m17h = A.amModel(FX.agents['17h']);
  const m40 = A.amModel(FX.agents['40']);
  app.innerHTML = ''
    + '<figure data-frame="K.1440" data-url="/kit"><div class="vp" data-w="1440" data-pointer="mouse" style="width:1440px">' + kitBody('m', false) + '</div></figure>'
    + '<figure data-frame="K.411" data-url="/kit-touch"><div class="vp w-411" data-w="411" data-pointer="touch" data-touch style="width:411px">' + kitBody('t', true) + '</div></figure>'
    + '<figure data-frame="A.1440" data-url="/agents"><div class="vp" data-w="1440" data-h="900" data-pointer="mouse" style="width:1440px"><div class="page">'
    + C.topBar({ subject: 'agents', short: '9 working', long: 'Agents · 9 working', status: 'snapshot 16:18', tone: 'ok' })
    + C.wbTabs('agents', { agents: 9 })
    + '<div class="am-split no-drw" data-am-split><div class="am-main">'
    + '<div class="am3" data-identity="agent-map" data-am-key="17h" data-am-live="0"></div>'
    + '<div class="am-sheet-pos" data-am-sheet></div>'
    + '<div class="am-below">' + amLogHtml(m17h) + amLegendHtml() + '</div>'
    + '</div></div></div></div></figure>'
    + '<figure data-frame="A.40" data-url="/agents"><div class="vp" data-w="1440" data-h="900" data-pointer="mouse" style="width:1440px"><div class="page">'
    + C.topBar({ subject: 'agents', short: '21 working', long: 'Agents · 21 working', status: 'snapshot 16:18', tone: 'ok' })
    + C.wbTabs('agents', { agents: 21 })
    + '<div class="am-split no-drw" data-am-split><div class="am-main">'
    + '<div class="am3" data-identity="agent-map" data-am-key="40" data-am-live="0"></div>'
    + '<div class="am-sheet-pos" data-am-sheet></div>'
    + '<div class="am-below">' + amLogHtml(m40) + amLegendHtml() + '</div>'
    + '</div></div></div></div></figure>';

  const cfgs = { '17h': mapCfg17h, '40': mapCfg40 };
  for (const amEl of document.querySelectorAll('.am3')) {
    amEl.dataset.am3 = JSON.stringify(cfgs[amEl.dataset.amKey]);
  }

  window.__ceMeasureMap = (W, H, nAgents) => {
    const data = FX.agents[String(nAgents)];
    const touch = C.isTouch(W);
    const top = 48 + 40;
    const chrome = top + 44;
    const hb = Math.max(260, (H || 900) - chrome - (W < 700 ? 8 : 20));
    const fullM = A.amModel(data);
    const working = [...fullM.byId.values()].filter(x => x.st === 'working' && !x.job && x.role !== 'director').length;
    const cfg = { set: nAgents, sel: null, signals: [], detail: null, hb, H: H || 0, chrome: top, touch, live: false, uid: 1, data };
    const host = document.getElementById('am-fit-host');
    host.innerHTML = '<div class="vp" data-w="' + W + '"' + (touch ? ' data-touch' : '') + ' style="width:' + W + 'px">'
      + '<div class="page">'
      + C.topBar({ subject: 'agents', short: working + ' working', long: 'Agents · ' + working + ' working', status: 'snapshot 16:18', tone: 'ok' })
      + C.wbTabs('agents', { agents: working })
      + '<div class="am-split no-drw" data-am-split><div class="am-main">'
      + '<div class="am3" data-identity="agent-map" data-am3="1" data-am-live="0"></div>'
      + '<div class="am-sheet-pos" data-am-sheet></div>'
      + '<div class="am-below">' + amLogHtml(fullM) + amLegendHtml() + '</div>'
      + '</div></div></div></div>';
    A.amMeasure();
    const el = host.querySelector('.am3');
    const a = new A.AgentMap(el, cfg);
    const st = el.querySelector('.am3-stage');
    try {
      return {
        tpl: a.L.tpl,
        detail: a.L.d,
        zoom: +a.zoom.toFixed(3),
        logPeek: el.dataset.logPeek,
        peekPx: a.peek,
        mapH: Math.ceil(a.L.h * a.zoom),
        screenH: a.hb,
        tight: !!a.L.tight,
        attnShown: [...a.M.byId.values()].filter(n => n.st === 'you' || n.st === 'failed').every(n => a.els.has(n.id)),
        zonesShown: a.M.zones.every(z => !z.sum.n || (z.head ? a.els.has(z.head.id) : z.fold ? a.els.has(z.fold.node.id) : z.units.some(u => a.els.has(u.node.id)))),
        touch: C.isTouch(W),
        minNodeH: Math.min(...[...a.els.values()].map(e => e.offsetHeight)),
        minText: Math.min(...[...el.querySelectorAll('.am3-canvas *')].filter(e => [...e.childNodes].some(c => c.nodeType === 3 && c.textContent.trim())).map(e => parseFloat(getComputedStyle(e).fontSize))),
        smallText: [...new Set([...el.querySelectorAll('.am3-canvas *')].filter(e => [...e.childNodes].some(c => c.nodeType === 3 && c.textContent.trim()) && parseFloat(getComputedStyle(e).fontSize) < 12).map(e => e.className + ':' + getComputedStyle(e).fontSize))].join(' '),
        stageW: st.clientWidth,
        mapW: Math.ceil(a.L.cw * a.zoom),
        used: +(a.L.used || 0).toFixed(3),
        folded: a.auto.size,
        nodes: a.els.size,
      };
    } finally {
      clearTimeout(a._t);
      host.innerHTML = '';
    }
  };

  Promise.all([document.fonts.ready, window.__ceWsProbeDone || Promise.resolve()]).then(() => {
    A.amMeasure();
    for (const amEl of document.querySelectorAll('.am3[data-am3]')) {
      const cfg = JSON.parse(amEl.dataset.am3);
      cfg.data = FX.agents[amEl.dataset.amKey];
      amEl._am = new A.AgentMap(amEl, cfg);
    }
    C.latMount();
    C.hitCells(app);
    requestAnimationFrame(() => requestAnimationFrame(() => {
      document.documentElement.dataset.ready = '1';
    }));
  });
})();
</script>
</body>
</html>`;
}

function agentMapHarnessHtml(iconsSvg) {
  return `<!DOCTYPE html>
<html lang="en" data-expect-ready="1">
<head>
<meta charset="utf-8">
<title>Agent Map Harness</title>
<link rel="stylesheet" href="/static/om-font.css">
<link rel="stylesheet" href="/static/om-ui.css">
<style>html, body { margin: 0; padding: 0; background: #000000; color: var(--text); }</style>
<script>${frozenClockScript()}</script>
</head>
<body>
${iconsSvg}
<div id="host" style="position:absolute;left:-99999px;top:0"></div>
<script src="/static/om-ui.js"></script>
<script src="/static/om-agent-map.js"></script>
<script>
(() => {
  const C = window.CEUI;
  C.useSink(markup => { const holder = document.createElement('template'); holder.innerHTML = markup; return holder.content; });
  const A = window.CEAM;

  document.fonts.load('12px "CE Source Code Pro"')
    .then(() => document.fonts.load('700 12px "CE Source Code Pro"'))
    .then(() => document.fonts.ready)
    .then(() => {
      A.amMeasure();
      document.documentElement.dataset.ready = '1';
    });
})();
</script>
</body>
</html>`;
}

function clockPageHtml() {
  return `<!DOCTYPE html>
<html lang="en" data-expect-ready="1">
<head>
<meta charset="utf-8">
<title>Frozen Clock Probe</title>
<script>${frozenClockScript()}</script>
</head>
<body>
<div id="clock-out"></div>
<script>
(() => {
  const fmt = new Intl.DateTimeFormat('en-GB', {
    timeZone: 'Asia/Shanghai',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  });
  const now = new Date();
  document.getElementById('clock-out').textContent = fmt.format(now);
  document.documentElement.dataset.clock = fmt.format(now);
  document.documentElement.dataset.epoch = String(Date.now());
  document.documentElement.dataset.ready = '1';
})();
</script>
</body>
</html>`;
}

export async function startHarnessServer({
  env = process.env,
  staticDir = STATIC_DIR,
  carriedAgentMap = CARRIED_AGENT_MAP,
  fixturesDir = FIXTURES_DIR,
  injectConsoleError = false,
  injectMissingAsset = false,
  injectWebSocketUrl = null,
  redirectMap = null,
  host = '127.0.0.1',
  port = 0,
} = {}) {
  const fixturesRaw = readFileSync(join(fixturesDir, 'fixtures.json'), 'utf8');
  const iconsSvg = readFileSync(join(staticDir, 'om-icons.svg'), 'utf8');
  const send = (res, status, contentType, body, extraHeaders = {}) => {
    res.writeHead(status, {
      'Content-Type': contentType,
      'Cache-Control': 'no-store',
      ...extraHeaders,
    });
    res.end(body);
  };

  let requestCount = 0;
  let upgradeCount = 0;
  const pathHits = {};
  const server = createServer((req, res) => {
    res.setHeader('Connection', 'close');
    const parsed = new URL(req.url || '/', 'http://127.0.0.1');
    const pathname = parsed.pathname;
    requestCount++;
    pathHits[pathname] = (pathHits[pathname] || 0) + 1;

    if (redirectMap && Object.prototype.hasOwnProperty.call(redirectMap, pathname)) {
      return send(res, 302, 'text/plain', 'Redirecting\n', { Location: redirectMap[pathname] });
    }

    if (pathname === '/static/om-agent-map.js') {
      if (!isRegularFile(carriedAgentMap)) return send(res, 404, 'text/plain', 'Not found\n');
      return send(res, 200, 'text/javascript; charset=utf-8', readFileSync(carriedAgentMap));
    }

    if (pathname.startsWith('/static/')) {
      const rel = pathname.slice('/static/'.length);
      if (!rel || rel.includes('..') || rel.startsWith('/')) return send(res, 404, 'text/plain', 'Not found\n');
      const target = resolve(staticDir, rel);
      if (!target.startsWith(resolve(staticDir) + '/') || !isRegularFile(target)) {
        return send(res, 404, 'text/plain', 'Not found\n');
      }
      return send(res, 200, MIME[extname(target)] || 'application/octet-stream', readFileSync(target));
    }

    if (pathname === '/api/fixture') {
      const fx = requireFixtureOptIn(req.url || '/', env, { fixturesDir });
      if (!fx.allowed) return send(res, fx.status, 'application/json', JSON.stringify({ error: fx.error }));
      return send(res, 200, 'application/json', JSON.stringify({
        version: fx.version,
        mode: fx.mode,
        clock: fx.clock,
        fixtures: JSON.parse(fixturesRaw),
      }));
    }

    if (pathname === '/harness/clock') {
      const fx = requireFixtureOptIn(req.url || '/', env, { fixturesDir });
      if (!fx.allowed) return send(res, fx.status, 'text/plain', fx.error + '\n');
      return send(res, 200, 'text/html; charset=utf-8', clockPageHtml());
    }

    if (pathname === '/harness/kit') {
      const fx = requireFixtureOptIn(req.url || '/', env, { fixturesDir });
      if (!fx.allowed) return send(res, fx.status, 'text/plain', fx.error + '\n');
      return send(
        res,
        200,
        'text/html; charset=utf-8',
        kitSpecimenHtml(fixturesRaw, iconsSvg, {
          injectConsoleError,
          injectMissingAsset,
          injectWebSocketUrl,
        }),
      );
    }

    if (pathname === '/harness/agent-map') {
      const fx = requireFixtureOptIn(req.url || '/', env, { fixturesDir });
      if (!fx.allowed) return send(res, fx.status, 'text/plain', fx.error + '\n');
      return send(res, 200, 'text/html; charset=utf-8', agentMapHarnessHtml(iconsSvg));
    }

    return send(res, 404, 'text/plain', 'Not found\n');
  });
  server.on('upgrade', (_req, socket) => {
    upgradeCount++;
    socket.destroy();
  });

  await new Promise((resolveListen, rejectListen) => {
    server.once('error', rejectListen);
    server.listen(port, host, () => resolveListen());
  });
  const addr = server.address();
  const baseUrl = `http://${host}:${addr.port}`;
  return {
    server,
    baseUrl,
    port: addr.port,
    get requestCount() { return requestCount; },
    get upgradeCount() { return upgradeCount; },
    get pathHits() { return { ...pathHits }; },
    close: () => new Promise(r => server.close(() => r())),
  };
}

// Shared Workboard renovation driver helpers (Releases & Steps Chromium suites).
export const WORK_SCREENS = Object.freeze([
  [3440, 1440], [2560, 1440], [1920, 1080], [1440, 900],
  [1024, 768], [768, 1024], [750, 665], [411, 793], [390, 844],
]);
export const TOUCH_WIDTHS = Object.freeze(new Set([390, 411, 750, 768]));
export const FIXED_NOW_ISO = FIXTURE_CLOCK.iso;
export const FIXED_NOW_MS = FIXTURE_CLOCK.epochMs;
export const FIXTURE_DAY_KEYS = Object.freeze([
  '2026-11-20', '2026-11-21', '2026-11-22', '2026-11-23', '2026-11-24', '2026-11-25', '2026-11-26',
  '2026-11-27', '2026-11-28', '2026-11-29', '2026-11-30', '2026-12-01', '2026-12-02', '2026-12-03',
]);

export function frozenClock(nowMs = FIXED_NOW_MS) {
  return `(() => {
    let current = ${nowMs};
    const RealDate = Date;
    class FrozenDate extends RealDate {
      constructor(...args) { super(...(args.length ? args : [current])); }
      static now() { return current; }
    }
    FrozenDate.UTC = RealDate.UTC;
    FrozenDate.parse = RealDate.parse;
    window.__setFrozenNow = ms => { current = ms; };
    window.Date = FrozenDate;
  })();`;
}

export async function runLayoutV3Check(page, w, h, { screens = WORK_SCREENS } = {}) {
  const probe = compactFrameProbe();
  const frameId = `${w}x${h}`;
  const prev = await page.evaluate(({ frameId, w }) => {
    const vp = document.querySelector('[data-page-root]');
    const saved = { bodyFrame: document.body.getAttribute('data-frame'), vpW: vp?.getAttribute('data-w') ?? null };
    document.body.dataset.frame = frameId;
    if (vp) vp.dataset.w = String(w);
    return saved;
  }, { frameId, w });
  try {
    const VPH = Object.fromEntries(screens);
    return await page.evaluate(`(${probe})({ rootSel: 'body', compact: true, VPH: ${JSON.stringify(VPH)} })`);
  } finally {
    await page.evaluate(({ bodyFrame, vpW }) => {
      const vp = document.querySelector('[data-page-root]');
      if (bodyFrame === null) document.body.removeAttribute('data-frame');
      else document.body.setAttribute('data-frame', bodyFrame);
      if (vp) {
        if (vpW === null) vp.removeAttribute('data-w');
        else vp.setAttribute('data-w', vpW);
      }
    }, prev);
  }
}

export function runPythonWriter(code) {
  const script = `import json, sys\nsys.path.insert(0, ${JSON.stringify(join(REPO_ROOT, 'kit', 'lib'))})\n` + code;
  return JSON.parse(execFileSync('python3', ['-I', '-c', script], { encoding: 'utf8', maxBuffer: 1 << 24 }));
}

export function renderWorkRoutes(pageExprs) {
  const entries = Object.entries(pageExprs)
    .map(([key, expr]) => `  ${JSON.stringify(key)}: assets.page(${expr}, 'test-csrf', 'owner@example.com').decode('utf-8'),`)
    .join('\n');
  return runPythonWriter(`
from om_browser_ui import server, web
assets = server.Assets()
csp = dict(web.security_headers({'origin': ''}))['Content-Security-Policy']
print(json.dumps({
${entries}
  'csp': csp,
  'prefix': assets.prefix,
}))
`);
}

export function loadFixtureJson() {
  return JSON.parse(readFileSync(join(FIXTURES_DIR, 'fixtures.json'), 'utf8'));
}

export function fixtureShipped14(fx) {
  return fx.releases.shipped14.map(([label, dd, shipped], i) => ({
    date: FIXTURE_DAY_KEYS[i], label, dd, dev: shipped,
    train: shipped === null ? null : i === fx.releases.shipped14.length - 1 ? 2 : 0,
    edge: i === fx.releases.shipped14.length - 1 ? 1 : null,
  }));
}

export function fixtureWorkAgents(count = 8) {
  return Array.from({ length: count }, (_, i) => ({
    node: `role:os/a${i}`, role: 'coordinator', status: 'working',
  }));
}

export function fixtureStep750(overrides = {}) {
  return {
    id: '750-orca-update',
    title: '#750 (One top-bar style): update Orca on dev',
    why: '',
    from: 'Director',
    created: '2026-12-03T15:18:00+08:00',
    _updated: '2026-12-03T15:18:00+08:00',
    status: 'open',
    order: 0,
    notes: '',
    blocker: '',
    parts: [],
    ...overrides,
  };
}

export function fixtureNeedsYouCard(overrides = {}) {
  return {
    kind: 'question',
    title: '#716 (Lean look on every page): accept top bar Option A?',
    from: 'Analyst',
    work_id: '716-top-bar-option',
    opened_at: Date.parse('2026-12-03T15:02:00+08:00') / 1000,
    expires_at: Date.parse('2026-12-03T22:00:00+08:00') / 1000,
    options: [],
    ...overrides,
  };
}

export function filterWorkScreens(group, { screens = WORK_SCREENS, touch = TOUCH_WIDTHS } = {}) {
  if (group === 'desk') return screens.filter(([w]) => !touch.has(w));
  if (group === 'touch') return screens.filter(([w]) => touch.has(w));
  return screens;
}

export async function startWorkHarnessServer({
  pageExprs,
  resolveHtml,
  boardResponder,
  answersResponder,
  defaultBoard,
  defaultAnswers,
  delayBoardMs = 0,
}) {
  const real = renderWorkRoutes(pageExprs);
  const server = createServer((req, res) => {
    res.setHeader('Connection', 'close');
    const u = new URL(req.url, 'http://127.0.0.1');
    const html = u.pathname === '/' ? real.dashboardHtml : resolveHtml?.(u.pathname, real);
    if (html !== undefined && html !== null) {
      res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8', 'Content-Security-Policy': real.csp });
      res.end(html);
      return;
    }
    if (u.pathname === '/api/status' && req.method === 'GET') {
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ ok: true, stop_control: { available: true, stopped: false } }));
      return;
    }
    if (u.pathname === '/api/om' && (u.searchParams.get('view') === 'board' || u.searchParams.get('view') === 'now')) {
      const send = async () => {
        const reply = boardResponder ? await boardResponder(req, u) : { status: 200, body: defaultBoard() };
        res.writeHead(reply.status, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' });
        res.end(JSON.stringify(reply.body));
      };
      const waitMs = typeof delayBoardMs === 'function' ? delayBoardMs(req, u) : delayBoardMs;
      if (waitMs > 0) setTimeout(send, waitMs);
      else send();
      return;
    }
    if (u.pathname === '/api/om' && u.searchParams.get('view') === 'answers') {
      const send = async () => {
        const reply = answersResponder ? await answersResponder(req, u) : { status: 200, body: defaultAnswers() };
        res.writeHead(reply.status, { 'Content-Type': 'application/json', 'Cache-Control': 'private, no-store' });
        res.end(JSON.stringify(reply.body));
      };
      send();
      return;
    }
    const prefixApp = `${real.prefix.replace(/\/$/, '')}/app/`;
    if (u.pathname.startsWith(prefixApp) || u.pathname.startsWith('/app/')) {
      const name = u.pathname.startsWith(prefixApp) ? u.pathname.slice(prefixApp.length) : u.pathname.slice('/app/'.length);
      const ext = name.slice(name.lastIndexOf('.'));
      try {
        const bytes = readFileSync(join(STATIC_DIR, name));
        res.writeHead(200, { 'Content-Type': MIME[ext] || 'application/octet-stream' });
        res.end(bytes);
      } catch {
        res.writeHead(404);
        res.end('not found');
      }
      return;
    }
    res.writeHead(404);
    res.end('not found');
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address();
  return { server, origin: `http://127.0.0.1:${port}` };
}

export async function withWorkBrowser(serverPromise, fn) {
  const { server, origin } = await serverPromise;
  const pw = await loadPlaywright();
  const browser = await pw.chromium.launch({ executablePath: chromiumExecutable(), headless: true });
  try {
    return await fn(browser, origin);
  } finally {
    await browser.close();
    server.closeAllConnections?.();
    server.close();
  }
}

export async function openWorkPage(browser, origin, {
  width = 1440,
  height = 900,
  touch = false,
  dark = false,
  freezeClock = false,
  installClockIso = null,
  initScripts = [],
} = {}) {
  const opts = dark
    ? { viewport: { width, height }, colorScheme: 'dark', reducedMotion: 'reduce', hasTouch: touch, isMobile: touch, deviceScaleFactor: 1 }
    : { viewport: { width, height } };
  const ctx = await createGuardedContext(browser, origin, opts);
  if (freezeClock) await ctx.addInitScript(frozenClock());
  for (const script of initScripts) await ctx.addInitScript(script);
  const page = await ctx.newPage();
  if (installClockIso) await page.clock.install({ time: new Date(installClockIso) });
  const diag = attachPageDiagnostics(page);
  return { ctx, page, diag };
}

export function attachBlinkMpaErrorFilter(page) {
  const unexpectedPageErrors = [];
  // Cross-document MPA navigation between two module-script pages under Playwright's route.fulfill
  // guard can race Blink's internal @view-transition opt-in check (empty JS stack); keep every JS error fatal.
  page.on('pageerror', e => {
    const isBlinkMpaAbort = e?.name === 'InvalidStateError' && !e?.stack
      && e?.message === 'Transition was aborted because of invalid state. ViewTransition opt-in disabled';
    if (!isBlinkMpaAbort) unexpectedPageErrors.push(`${e?.name || 'Error'}: ${e?.message || e}`);
  });
  return unexpectedPageErrors;
}

export async function topPlatformFontFamily(page, selector = '.panel-hd .hd-l') {
  const cdp = await page.context().newCDPSession(page);
  await cdp.send('DOM.enable');
  await cdp.send('CSS.enable');
  const { root } = await cdp.send('DOM.getDocument');
  const { nodeId } = await cdp.send('DOM.querySelector', { nodeId: root.nodeId, selector });
  const { fonts } = await cdp.send('CSS.getPlatformFontsForNode', { nodeId });
  await cdp.detach();
  return fonts.sort((a, b) => b.glyphCount - a.glyphCount)[0]?.familyName || '';
}
