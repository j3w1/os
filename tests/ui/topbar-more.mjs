// Focused Chromium regressions and More menu for #851 slice 1 (narrowed shared More menu navigation).
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { execFileSync } from 'node:child_process';
import { existsSync, readFileSync } from 'node:fs';
import { dirname, extname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  FIXTURE_CLOCK,
  attachPageDiagnostics,
  chromiumExecutable,
  createGuardedContext,
  frozenClockScript,
  loadPlaywright,
  waitForPageReady,
} from './harness.mjs';

const HERE = dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = resolve(HERE, '..', '..');
const STATIC_ROOT = join(REPO_ROOT, 'kit', 'browser', 'ui', 'static');
const MIME = {
  '.css': 'text/css; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.svg': 'image/svg+xml',
  '.woff2': 'font/woff2',
  '.png': 'image/png',
};

const RENDER_PY = `
import json, pathlib, sys
sys.path.insert(0, str(pathlib.Path('kit/lib').resolve()))
import om_browser_instances as instances
from om_browser_ui import server
assets = server.Assets(server.UI_ROOT)
route = sys.argv[1]
inst = instances.MAIN
if route == '/missing':
    page_name, csrf = server.NOT_FOUND_PAGE, ''
elif route == '/':
    page_name, csrf = server.DASHBOARD_PAGE, 'fixture-csrf'
elif route == '/agents':
    page_name, csrf = server.AGENTS_PAGE, 'fixture-csrf'
elif route == '/releases':
    page_name, csrf = server.RELEASES_PAGE, 'fixture-csrf'
elif route == '/steps':
    page_name, csrf = server.STEPS_PAGE, 'fixture-csrf'
elif route == '/usage':
    page_name, csrf = server.USAGE_PAGE, 'fixture-csrf'
elif route == '/previews':
    page_name, csrf = server.PREVIEWS_PAGE, 'fixture-csrf'
elif route in server.SYSTEM_ROUTES:
    page_name, csrf = server.SYSTEM_ROUTES[route], 'fixture-csrf'
elif route == '/browser':
    page_name, csrf = server.BROWSER_PAGE, 'fixture-csrf'
elif route == '/files':
    page_name, csrf = server.FILES_PAGE, 'fixture-csrf'
elif route == '/phone':
    page_name, csrf = server.PHONE_PAGE, 'fixture-csrf'
elif route in server.PASSWORDS_ROUTES:
    page_name, csrf = server.PASSWORDS_PAGE, 'fixture-csrf'
else:
    raise ValueError(route)
body = assets.page(page_name, csrf, 'j3w1', instance=inst, missing=route, path=route).decode('utf-8')
print(json.dumps({'prefix': assets.prefix, 'html': body}))
`;

const pageCache = new Map();
function renderRoute(route) {
  const key = route;
  if (!pageCache.has(key)) {
    const out = execFileSync('python3', ['-c', RENDER_PY, route], {
      cwd: REPO_ROOT, encoding: 'utf8',
    });
    pageCache.set(key, JSON.parse(out));
  }
  return pageCache.get(key);
}

const SAMPLE_AGENTS = [
  { node: 'os/lead', role: 'lead', status: 'working', title: 'Lead', project: 'os' },
  { node: 'os/coord-1', role: 'coordinator', status: 'working', title: 'Coord 1', project: 'os' },
  { node: 'os/worker-1', role: 'implementer', status: 'working', title: 'Builder 1', project: 'os' },
  { node: 'os/idle-1', role: 'reviewer', status: 'idle', title: 'Reviewer', project: 'os' },
];

const EXPECTED_DESTS = [
  ['System', '/system/forge'],
  ['Previews', '/previews'],
  ['Files', '/files'],
  ['Passwords', '/passwords/sign-ins'],
  ['Machine', '/system/machine'],
];

async function startFixtureServer() {

  const sample = renderRoute('/files');
  const prefix = sample.prefix;
  let deferredMoreApiCalls = 0;
  const server = createServer((req, res) => {
    const url = new URL(req.url, 'http://127.0.0.1');
    const send = (status, type, body) => {
      res.writeHead(status, { 'Content-Type': type, 'Cache-Control': 'no-store' });
      res.end(body);
    };
    const json = (payload, status = 200) => send(status, 'application/json', JSON.stringify(payload));

    if (url.pathname.startsWith(prefix + 'app/')) {
      const rel = url.pathname.slice(prefix.length + 4);
      const target = resolve(STATIC_ROOT, rel);
      if (target.startsWith(STATIC_ROOT + '/') && existsSync(target) && MIME[extname(target)]) {
        return send(200, MIME[extname(target)], readFileSync(target));
      }
      return send(404, 'text/plain', 'not found');
    }
    if (url.pathname.startsWith(prefix + 'novnc/')) {
      const vendor = join(REPO_ROOT, 'kit', 'browser', 'ui', 'vendor', 'novnc');
      const target = resolve(vendor, url.pathname.slice(prefix.length + 6));
      if (target.startsWith(vendor + '/') && existsSync(target) && MIME[extname(target)]) {
        return send(200, MIME[extname(target)], readFileSync(target));
      }
      return send(404, 'text/plain', 'not found');
    }
    if (url.pathname === '/api/topbar/more') {
      deferredMoreApiCalls++;
      return json({ ok: false }, 404);
    }
    if (url.pathname === '/api/om') {
      const view = url.searchParams.get('view');
      const nowEpoch = Math.floor(FIXTURE_CLOCK.epochMs / 1000);
      const build = {
        snapshot_at: nowEpoch,
        records_at: '2026-12-03T16:18:00+08:00',
        stale: false,
        needs_you: { cards: [] },
        release_history: { current: { dev: { version: '5.0.231', state: 'verified' }, edge: { version: '5.0.231', state: 'verified' } }, notes: [] },
        release_rows: [],
        usage: { ok: true, providers: [{ provider: 'claude', used_percent: 41 }] },
      };
      if (view === 'now' || view === 'board') {
        return json({ ok: true, board: { agents: SAMPLE_AGENTS, work: [], steps: [], releases: [], build: [build] } });
      }
      if (view === 'agents') {
        return json({ ok: true, tab: { agents: SAMPLE_AGENTS, work: [], build: { snapshot_at: nowEpoch, stale: false } } });
      }
      if (view === 'usage') {
        return json({ ok: true, tab: { build: { snapshot_at: nowEpoch, stale: false, usage: { ok: true, providers: [{ provider: 'claude', used_percent: 41 }], per_day: [] } } } });
      }
      if (view === 'answers') {
        return json({ ok: true, answers: { answers: [], coverage: 'complete', omitted_answers: 0 }, snapshot: 'fresh', state: 'complete' });
      }
    }
    if (url.pathname === '/api/system') {
      const nowEpoch = Math.floor(FIXTURE_CLOCK.epochMs / 1000);
      return json({
        snapshot_at: nowEpoch,
        agents: { available: true, working: 3 },
        releases: { available: true, dev: '5.0.231', edge: '5.0.231', orca: '1.10.2' },
        tailnet: { checked: true, nodes: {} },
        memory: { checked: true, memory_bytes: { MemTotal: 62 * 1024 ** 3, MemAvailable: 37 * 1024 ** 3 } },
        pressure: { cpu: { checked: true, some_avg60: 0.4, full_avg60: null }, memory: { checked: true, some_avg60: 0.0, full_avg60: 0.0 }, io: { checked: true, some_avg60: 0.1, full_avg60: 0.0 } },
        load: { checked: true, values: [1.1, 1.0, 0.9] },
        disks: {
          '/': { status: 'ok', mount: '/', total_bytes: 80 * 1024 ** 3, used_bytes: 30 * 1024 ** 3, free_bytes: 50 * 1024 ** 3, used_percent: 37.5, level: 'PASS' },
          '/home': { status: 'part_of_root', mount: '/home' },
          '/boot': { status: 'ok', mount: '/boot', total_bytes: 1024 ** 3, used_bytes: 80 * 1024 ** 2, free_bytes: 944 * 1024 ** 2, used_percent: 7.8, level: 'PASS' },
        },
        previews: { available: true, count: 0, running_count: 0, expired_count: 0 },
        monitor_findings: { available: true, status: 'complete', incomplete: false, omitted: 0, sweep_at: nowEpoch, items: [{ key: 'dev/release', level: 'WARN', words: 'One note', judged_at: nowEpoch }] },
      });
    }
    if (url.pathname === '/api/previews') {
      return json({ ok: true, available: true, count: 0, running_count: 0, expired_count: 0, items: [], observed_at: '2026-12-03T16:18:00+08:00' });
    }
    if (url.pathname === '/api/files') {
      return json({ ok: true, downloads: Array.from({ length: 14 }, (_, i) => ({ name: `f${i}.txt`, state: 'complete', size: 120, completed_at: '2026-12-03T15:00:00+08:00' })), free_bytes: 18 * 1024 ** 3, folder: '/home/j3w1/Downloads/om-browser' });
    }
    if (url.pathname === '/api/auth/waits') {
      return json({ ok: true, waits: [{ request_id: 'w1', kind: 'code', state: 'pending', service_label: 'GitHub', account_label: 'j3w1' }] });
    }
    if (url.pathname === '/api/pm/tree') return json({ ok: true, accounts: [], store: { generation: 1, read_at: '2026-12-03T16:15:00+08:00' } });
    if (url.pathname === '/api/pm/offers') return json({ ok: true, offers: [] });
    if (url.pathname === '/api/pm/pending') return json({ ok: true, proposals: [] });
    if (url.pathname === '/api/pm/cert/tabs') return json({ ok: true, tabs: [], warnings: [], exceptions: [] });
    if (url.pathname === '/api/pm/cert/list') return json({ ok: true, exceptions: [] });
    if (url.pathname === '/api/status') {
      return json({ ok: true, status: { mode: 'agents', activity: { who: 'Scout', what: 'checking', since: '16:00' } }, owner_has_control: false, status_sample: 1 });
    }
    if (url.pathname === '/api/phone') {
      return json({ ok: true, phones: [] });
    }
    if (url.pathname === '/api/fill/tabs') return json({ ok: true, tabs: [] });
    if (url.pathname === '/api/om/comms/stream') {
      res.writeHead(200, { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-store' });
      return res.end(': ok\n\n');
    }

    const rendered = renderRoute(url.pathname);
    return send(url.pathname === '/missing' ? 404 : 200, 'text/html; charset=utf-8', rendered.html);
  });
  await new Promise(done => server.listen(0, '127.0.0.1', done));
  const { port } = server.address();
  return {
    base: `http://127.0.0.1:${port}`,
    get deferredMoreApiCalls() { return deferredMoreApiCalls; },
    close: () => new Promise(done => {
      server.closeAllConnections?.();
      server.close(done);
    }),
  };
}

function offlineSockets() {
  class FakeSocket extends EventTarget {
    static CONNECTING = 0;
    static OPEN = 1;
    static CLOSING = 2;
    static CLOSED = 3;
    readyState = 0;
    protocol = '';
    binaryType = 'arraybuffer';
    onerror = null;
    onmessage = null;
    onopen = null;
    onclose = null;
    constructor() {
      super();
      setTimeout(() => {
        if (this.readyState !== 0) return;
        this.readyState = 1;
        const ev = new Event('open');
        this.onopen?.(ev);
        this.dispatchEvent(ev);
      }, 0);
    }
    send() {}
    close() {
      this.readyState = 3;
      const ev = new CloseEvent('close', { wasClean: true });
      this.onclose?.(ev);
      this.dispatchEvent(ev);
    }
  }
  window.WebSocket = FakeSocket;
}

async function openRoute(browser, base, route, viewport = [1280, 800], { legacy = false } = {}) {
  const originViolations = [];
  const context = await createGuardedContext(browser, base, {
    viewport: { width: viewport[0], height: viewport[1] }, colorScheme: 'dark', reducedMotion: 'reduce',
  }, { onViolation: m => originViolations.push(m) });
  await context.addInitScript(frozenClockScript(FIXTURE_CLOCK));
  await context.addInitScript(offlineSockets);
  const page = await context.newPage();
  const diagnostics = attachPageDiagnostics(page, { originViolations });
  await page.goto(base + route, { waitUntil: 'load' });
  if (legacy) {
    await page.locator('#more-toggle').waitFor({ state: 'visible' });
    await page.waitForFunction(() => document.documentElement.style.getPropertyValue('--viewer-bar-bottom') !== '');
  } else {
    await waitForPageReady(page);
  }
  return { context, page, diagnostics };
}

async function testRouteCoverage(browser) {
  const srv = await startFixtureServer();
  try {
    const sharedRoutes = [
      '/', '/agents', '/releases', '/steps', '/usage',
      '/system/forge', '/system/machine', '/previews',
      '/phone', '/files', '/passwords/sign-ins',
    ];
    for (const route of sharedRoutes) {
      const { context, page, diagnostics } = await openRoute(browser, srv.base, route);
      try {
        const moreBtn = page.locator('.utb .utb-more');
        assert.equal(await moreBtn.count(), 1, `${route}: .utb-more present`);
        assert.equal(await moreBtn.getAttribute('data-tip'), null, `${route}: no redundant D92 data-tip on More`);
        assert.equal(await moreBtn.getAttribute('title'), null, `${route}: no redundant D92 title on More`);
        await moreBtn.click();
        const menu = page.locator('.utb .utb-menu');
        await menu.waitFor({ state: 'visible' });
        const items = await menu.locator('a.menu-item[role="menuitem"]').evaluateAll(els => els.map(a => ({
          label: a.querySelector('span')?.textContent.trim(),
          href: a.getAttribute('href'),
          hasSmall: Boolean(a.querySelector('small')),
          title: a.getAttribute('title'),
          tip: a.getAttribute('data-tip'),
        })));
        assert.deepEqual(items.map(i => [i.label, i.href]), EXPECTED_DESTS, `${route}: exact 5 More destinations`);
        assert.ok(items.every(i => !i.hasSmall), `${route}: zero deferred More badges rendered`);
        assert.ok(items.every(i => i.title === null && i.tip === null), `${route}: no redundant tooltips on More items`);

        if (route === '/files') {
          assert.equal(await menu.locator('#refresh').isVisible(), true, '/files retains Refresh in More menu');
          assert.equal((await menu.locator('#folder').textContent()).trim(), '/home/j3w1/Downloads/om-browser');
        } else {
          assert.equal(await menu.locator('#refresh').count(), 0, `${route}: no Files extras leaked`);
        }

        await page.keyboard.press('Escape');
        assert.equal(await menu.count(), 0, `${route}: Escape closes More menu`);
        assert.equal(await moreBtn.getAttribute('aria-expanded'), 'false', `${route}: aria-expanded resets`);
        assert.deepEqual(diagnostics.all(), [], `${route}: zero diagnostics`);
      } finally {
        await context.close();
      }
    }

    // Not-found (404): More opens cleanly with real local destinations and zero badges
    {
      const { context, page, diagnostics } = await openRoute(browser, srv.base, '/missing');
      try {
        await page.locator('.utb .utb-more').click();
        const menu = page.locator('.utb .utb-menu');
        await menu.waitFor({ state: 'visible' });
        const items = await menu.locator('a.menu-item[role="menuitem"]').evaluateAll(els => els.map(a => ({
          label: a.querySelector('span')?.textContent.trim(),
          href: a.getAttribute('href'),
          hasSmall: Boolean(a.querySelector('small')),
        })));
        assert.deepEqual(items.map(i => [i.label, i.href]), EXPECTED_DESTS, '/missing More destinations');
        assert.ok(items.every(i => !i.hasSmall), '/missing zero badges');
        const non404 = diagnostics.all().filter(d => !d.includes('HTTP 404') && !d.includes('status of 404 (Not Found)'));
        assert.deepEqual(non404, [], '/missing zero non-404 diagnostics');
      } finally {
        await context.close();
      }
    }
    assert.equal(srv.deferredMoreApiCalls, 0, 'main routes must never request deferred /api/topbar/more');
  } finally {
    await srv.close();
  }

}

// Shared More keyboard focus, arrows, Escape inside/outside, and #852 tip-hold hook.
async function testSharedMoreKeyboardFocusAndEscape(browser) {
  const srv = await startFixtureServer();
  try {
    const { context, page, diagnostics } = await openRoute(browser, srv.base, '/');
    try {
      const moreBtn = page.locator('.utb .utb-more');
      const menu = page.locator('.utb .utb-menu');

      // 1. Open via keyboard -> arrows navigate -> Escape from inside restores focus to trigger
      await moreBtn.focus();
      await page.keyboard.press('Enter');
      await menu.waitFor({ state: 'visible' });
      assert.equal(await page.evaluate(() => document.activeElement?.dataset?.moreKey), 'system', 'keyboard open focuses first menu item');
      await page.keyboard.press('ArrowDown');
      assert.equal(await page.evaluate(() => document.activeElement?.dataset?.moreKey), 'previews', 'ArrowDown moves to next item');
      await page.keyboard.press('End');
      assert.equal(await page.evaluate(() => document.activeElement?.dataset?.moreKey), 'machine', 'End moves to last item');
      await page.keyboard.press('Home');
      assert.equal(await page.evaluate(() => document.activeElement?.dataset?.moreKey), 'system', 'Home moves to first item');
      await page.keyboard.press('Escape');
      assert.equal(await menu.count(), 0, 'Escape from menu closes More');
      assert.equal(await page.evaluate(() => document.activeElement?.classList.contains('utb-more')), true, 'Escape from menu restores focus to trigger');

      // 2. Open via mouse click -> focus trigger -> Escape from trigger restores/keeps focus on trigger
      await moreBtn.click();
      await menu.waitFor({ state: 'visible' });
      await moreBtn.focus();
      await page.keyboard.press('Escape');
      assert.equal(await menu.count(), 0, 'Escape from trigger closes More');
      assert.equal(await page.evaluate(() => document.activeElement?.classList.contains('utb-more')), true, 'Escape from trigger keeps focus on trigger');

      // 3. Keyboard focus leaving via Shift+Tab closes menu and does NOT steal focus back to More
      await moreBtn.focus();
      await page.keyboard.press('Enter');
      await menu.waitFor({ state: 'visible' });
      await page.keyboard.press('Shift+Tab');
      assert.equal(await menu.count(), 1, 'Shift+Tab to trigger stays inside wrap');
      await page.keyboard.press('Shift+Tab');
      assert.equal(await menu.count(), 0, 'keyboard focus leaving wrap closes More menu');
      assert.equal(await page.evaluate(() => document.activeElement?.classList.contains('utb-more')), false, 'focus leave does not steal focus back');

      // 4. Escape pressed OUTSIDE must NOT steal focus, consume Escape, or reopen
      await moreBtn.click();
      await menu.waitFor({ state: 'visible' });
      const outsideRes = await page.evaluate(() => {
        document.activeElement?.blur?.();
        let seen = false;
        let prevented = null;
        const onEsc = e => {
          if (e.key === 'Escape') {
            seen = true;
            prevented = e.defaultPrevented;
          }
        };
        window.addEventListener('keydown', onEsc, { once: true });
        document.body.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
        return {
          seen,
          prevented,
          menuOpen: Boolean(document.querySelector('.utb .utb-menu')),
          stoleFocus: Boolean(document.activeElement?.classList?.contains('utb-more')),
        };
      });
      assert.equal(outsideRes.menuOpen, false, 'Escape outside closes More menu');
      assert.equal(outsideRes.stoleFocus, false, 'Escape outside must NOT steal focus to More trigger');
      assert.equal(outsideRes.seen, true, 'Escape outside must NOT consume/stopPropagation Escape');
      assert.equal(outsideRes.prevented, false, 'Escape outside must NOT preventDefault Escape');

      // The train tooltip runtime requires a trusted pointer gesture to arm tip-hold.
      await page.evaluate(() => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.id = 'tip-hold-probe';
        btn.dataset.tip = 'Hook probe';
        btn.style.cssText = 'position:fixed;bottom:12px;left:12px;width:28px;height:28px;z-index:1000';
        document.querySelector('[data-page-root]').append(btn);
      });
      const probe = page.locator('#tip-hold-probe');
      const box = await probe.boundingBox();
      const touch = await context.newCDPSession(page);
      await touch.send('Input.dispatchTouchEvent', {
        type: 'touchStart', touchPoints: [{ x: box.x + box.width / 2, y: box.y + box.height / 2 }],
      });
      try {
        await page.locator('#tip').filter({ hasText: 'Hook probe' }).waitFor({ state: 'visible' });
      } finally {
        await touch.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
        await touch.detach();
        await probe.evaluate(btn => btn.remove());
      }

      // The #907 page-root lifetime owns the More menu and its event handlers.
      await moreBtn.click();
      await menu.waitFor({ state: 'visible' });
      const root = page.locator('[data-page-root]');
      await root.evaluate(node => window.CESite.dispose(node));
      assert.equal(await menu.count(), 0, 'disposing the root closes More');
      assert.equal(await moreBtn.getAttribute('aria-expanded'), 'false', 'disposing resets the More trigger');
      await moreBtn.click();
      assert.equal(await menu.count(), 0, 'the disposed More trigger cannot reopen the menu');
      await root.evaluate(node => window.CESite.boot(node));
      await moreBtn.focus();
      await page.keyboard.press('Enter');
      await menu.waitFor({ state: 'visible' });
      await page.keyboard.press('ArrowDown');
      assert.equal(await page.evaluate(() => document.activeElement?.dataset?.moreKey), 'previews',
        'reboot binds More keyboard handling once');
      await page.keyboard.press('Escape');
      assert.equal(await menu.count(), 0, 'Escape closes More after reboot');
      assert.deepEqual(diagnostics.all(), [], 'keyboard/focus/Escape test zero diagnostics');
    } finally {
      await context.close();
    }
  } finally {
    await srv.close();
  }
}

// (a4.6) Regression for BOTH real Browser (/browser) and Phone (/phone) viewer handlers:
// keyboard open places focus in menu, arrows navigate, Escape inside closes & returns to trigger,
// focus leaving dismisses, Escape outside is not consumed & does not focus canvas/phone-view,
// pointer & drawer/dialog behavior preserved, and all 5 More destinations present with zero badges.
async function testViewerMoreA46BothVariants(browser) {
  const srv = await startFixtureServer();
  try {
    const variants = [
      {
        name: 'browser',
        route: '/browser',
        legacy: false,
        toggleSel: '#browser-topbar #more-toggle',
        siteItemSel: '#more-menu [data-more-site-links] a.menu-item[role="menuitem"]',
        secondItemId: 'scale-toggle',
      },
    ];
    for (const v of variants) {
      const { context, page, diagnostics } = await openRoute(browser, srv.base, v.route, [1280, 800], { legacy: v.legacy });
      try {
        const moreBtn = page.locator(v.toggleSel);
        const menu = page.locator('#more-menu');
        assert.equal(await moreBtn.getAttribute('data-tip'), null, `${v.name}: no redundant D92 data-tip on #more-toggle`);
        assert.equal(await moreBtn.getAttribute('title'), null, `${v.name}: no redundant D92 title on #more-toggle`);
        if (v.name === 'browser') {
          const box = await moreBtn.boundingBox();
          await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
          assert.equal(await page.locator('#tip').evaluate(t => t.hidden), true, 'browser D92: no redundant More hover popup at 1280px');
        }

        // 1. Keyboard open places focus inside #more-menu on first visible enabled item (#reconnect)
        await moreBtn.focus();
        await page.keyboard.press('Enter');
        await menu.waitFor({ state: 'visible' });
        assert.equal(await moreBtn.getAttribute('aria-expanded'), 'true', `${v.name}: keyboard open sets aria-expanded`);
        assert.equal(await page.evaluate(() => document.activeElement?.id), 'reconnect',
          `${v.name}: keyboard open must place focus in menu (#reconnect)`);

        // Verify View, Tools, and exact 5 More destinations with zero deferred badges
        assert.equal(await menu.locator('#reconnect').isVisible(), true, `${v.name}: retains View tools`);
        assert.equal(await menu.locator('#files-open').isVisible(), true, `${v.name}: retains Files drawer tool`);
        assert.equal(await menu.locator('#details-open').isVisible(), true, `${v.name}: retains Details drawer tool`);
        assert.equal(await menu.locator('#help-open').isVisible(), true, `${v.name}: retains Help drawer tool`);
        assert.equal(await menu.locator('small, [data-more-meta]').count(), 0, `${v.name}: zero deferred More badges`);
        const siteItems = await page.locator(v.siteItemSel).evaluateAll(els =>
          els.map(a => [a.querySelector('span')?.textContent.trim(), a.getAttribute('href')]));
        assert.deepEqual(siteItems, EXPECTED_DESTS, `${v.name}: exact 5 More destinations`);

        // 2. Arrow, Home, and End navigation across View, Tools, and More destinations
        await page.keyboard.press('ArrowDown');
        assert.equal(await page.evaluate(() => document.activeElement?.id), v.secondItemId, `${v.name}: ArrowDown moves to #${v.secondItemId}`);
        await page.keyboard.press('ArrowUp');
        assert.equal(await page.evaluate(() => document.activeElement?.id), 'reconnect', `${v.name}: ArrowUp moves back to #reconnect`);
        await page.keyboard.press('End');
        assert.equal(await page.evaluate(() => document.activeElement?.dataset?.moreKey), 'machine', `${v.name}: End moves to last More destination (machine)`);
        await page.keyboard.press('ArrowDown');
        assert.equal(await page.evaluate(() => document.activeElement?.id), 'reconnect', `${v.name}: ArrowDown wraps to first item`);
        await page.keyboard.press('ArrowUp');
        assert.equal(await page.evaluate(() => document.activeElement?.dataset?.moreKey), 'machine', `${v.name}: ArrowUp wraps to last item`);
        await page.keyboard.press('Home');
        assert.equal(await page.evaluate(() => document.activeElement?.id), 'reconnect', `${v.name}: Home moves to first item`);

        // 3. Escape from inside #more-menu consumes Escape, closes menu, and returns focus to #more-toggle
        await page.evaluate(() => {
          window.__escInsideLeaked = false;
          window.__escInsideListener = e => { if (e.key === 'Escape') window.__escInsideLeaked = true; };
          window.addEventListener('keydown', window.__escInsideListener);
        });
        await page.keyboard.press('Escape');
        const escInside = await page.evaluate(() => {
          window.removeEventListener('keydown', window.__escInsideListener);
          return {
            leaked: window.__escInsideLeaked,
            hidden: document.getElementById('more-menu')?.hidden,
            expanded: document.getElementById('more-toggle')?.getAttribute('aria-expanded'),
            activeId: document.activeElement?.id,
          };
        });
        assert.equal(escInside.hidden, true, `${v.name}: Escape inside closes #more-menu`);
        assert.equal(escInside.expanded, 'false', `${v.name}: Escape inside resets aria-expanded`);
        assert.equal(escInside.activeId, 'more-toggle', `${v.name}: Escape inside returns focus to #more-toggle`);
        assert.equal(escInside.leaked, false, `${v.name}: Escape inside is consumed`);

        // 4. Focus leaving (#more-menu / #more-toggle) dismisses without stealing focus back
        await moreBtn.focus();
        await page.keyboard.press('Enter');
        await menu.waitFor({ state: 'visible' });
        await page.keyboard.press('Shift+Tab');
        assert.equal(await menu.isVisible(), true, `${v.name}: Shift+Tab to #more-toggle stays open`);
        assert.equal(await page.evaluate(() => document.activeElement?.id), 'more-toggle', `${v.name}: Shift+Tab landed on #more-toggle`);
        await page.keyboard.press('Shift+Tab');
        assert.equal(await menu.isHidden(), true, `${v.name}: focus leaving dismisses #more-menu`);
        assert.equal(await moreBtn.getAttribute('aria-expanded'), 'false', `${v.name}: focus leave resets aria-expanded`);
        assert.notEqual(await page.evaluate(() => document.activeElement?.id), 'more-toggle', `${v.name}: focus leave does not steal focus back`);

        // 5. Pointer open preserves pointer behavior (does not focus #reconnect) AND pointer click on [data-screen-focus] item works
        await moreBtn.click();
        await menu.waitFor({ state: 'visible' });
        assert.notEqual(await page.evaluate(() => document.activeElement?.id), 'reconnect', `${v.name}: pointer click preserves pointer focus behavior`);
        if (v.name === 'browser') {
          const scaleBefore = (await menu.locator('#scale-toggle').textContent()).trim();
          await menu.locator('#scale-toggle').click();
          assert.equal(await menu.isHidden(), true, `${v.name}: pointer click on #scale-toggle closes menu`);
          await moreBtn.click();
          await menu.waitFor({ state: 'visible' });
          const scaleAfter = (await menu.locator('#scale-toggle').textContent()).trim();
          assert.notEqual(scaleAfter, scaleBefore, `${v.name}: pointer click on #scale-toggle toggled view scale`);
          await moreBtn.click();
          assert.equal(await menu.isHidden(), true, `${v.name}: second pointer click closes #more-menu`);
        } else {
          await menu.locator('#reconnect').click();
          assert.equal(await menu.isHidden(), true, `${v.name}: pointer click on #reconnect closes menu`);
          await moreBtn.click();
          await menu.waitFor({ state: 'visible' });
          await moreBtn.click();
          assert.equal(await menu.isHidden(), true, `${v.name}: second pointer click closes #more-menu`);
        }

        // 6. Escape pressed OUTSIDE closes #more-menu, is NOT consumed, and does NOT focus canvas or #phone-view
        await moreBtn.click();
        await menu.waitFor({ state: 'visible' });
        const escOutside = await page.evaluate(() => {
          document.activeElement?.blur?.();
          let seen = false;
          let prevented = null;
          const onEsc = e => {
            if (e.key === 'Escape') {
              seen = true;
              prevented = e.defaultPrevented;
            }
          };
          window.addEventListener('keydown', onEsc, { once: true });
          document.body.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', code: 'Escape', bubbles: true, cancelable: true }));
          const active = document.activeElement;
          const screen = document.getElementById('screen');
          const phoneView = document.getElementById('phone-view');
          return {
            seen,
            prevented,
            hidden: document.getElementById('more-menu')?.hidden,
            expanded: document.getElementById('more-toggle')?.getAttribute('aria-expanded'),
            focusedToggle: active?.id === 'more-toggle',
            focusedCanvas: Boolean(active && screen && screen.contains(active)),
            focusedPhoneView: Boolean(active && phoneView && (active === phoneView || phoneView.contains(active))),
          };
        });
        assert.equal(escOutside.hidden, true, `${v.name}: Escape outside closes #more-menu`);
        assert.equal(escOutside.expanded, 'false', `${v.name}: Escape outside resets aria-expanded`);
        assert.equal(escOutside.seen, true, `${v.name}: Escape outside must NOT be consumed`);
        assert.equal(escOutside.prevented, false, `${v.name}: Escape outside must NOT be defaultPrevented`);
        assert.equal(escOutside.focusedToggle, false, `${v.name}: Escape outside must NOT steal focus to trigger`);
        assert.equal(escOutside.focusedCanvas, false, `${v.name}: Escape outside must NOT focus canvas`);
        assert.equal(escOutside.focusedPhoneView, false, `${v.name}: Escape outside must NOT focus phone view`);

        // 7. (a6.1) Both orders of More and Connection details in Browser and Phone:
        //    Order A: More -> Connection details (pointer and keyboard) closes More, opens Connection details, Escape closes drawer.
        await moreBtn.click();
        await menu.waitFor({ state: 'visible' });
        await menu.locator('#details-open').click();
        assert.equal(await menu.isHidden(), true, `${v.name}: pointer Connection details closes #more-menu`);
        await page.locator('#details-drawer').waitFor({ state: 'visible' });
        await page.keyboard.press('Escape');
        assert.equal(await page.locator('#details-drawer').isHidden(), true, `${v.name}: Escape closes open Connection details`);

        //    Order A (keyboard): open More -> focus Connection details -> Enter opens drawer -> Escape closes drawer.
        await moreBtn.focus();
        await page.keyboard.press('Enter');
        await menu.waitFor({ state: 'visible' });
        await menu.locator('#details-open').focus();
        await page.keyboard.press('Enter');
        assert.equal(await menu.isHidden(), true, `${v.name}: keyboard Connection details closes #more-menu`);
        await page.locator('#details-drawer').waitFor({ state: 'visible' });
        assert.equal(await page.evaluate(() => document.activeElement?.id), 'details-drawer',
          `${v.name}: opening Connection details focuses #details-drawer`);

        //    Order B (keyboard inside More over open Connection details):
        //    Connection details is open -> open More via keyboard -> Escape inside More dismisses ONLY More
        //    and returns focus to #more-toggle before applying the document drawer Escape shortcut.
        await moreBtn.focus();
        await page.keyboard.press('Enter');
        await menu.waitFor({ state: 'visible' });
        assert.equal(await page.locator('#details-drawer').isVisible(), true, `${v.name}: Connection details remains open behind More`);
        assert.equal(await page.evaluate(() => document.activeElement?.id), 'reconnect',
          `${v.name}: keyboard More over Connection details focuses #reconnect`);
        await page.evaluate(() => {
          window.__escOverDrawerLeaked = false;
          window.__escOverDrawerFn = e => { if (e.key === 'Escape') window.__escOverDrawerLeaked = true; };
          window.addEventListener('keydown', window.__escOverDrawerFn);
        });
        await page.keyboard.press('Escape');
        const escInsideOverDrawer = await page.evaluate(() => {
          window.removeEventListener('keydown', window.__escOverDrawerFn);
          return {
            leaked: window.__escOverDrawerLeaked,
            menuHidden: document.getElementById('more-menu')?.hidden,
            expanded: document.getElementById('more-toggle')?.getAttribute('aria-expanded'),
            drawerHidden: document.getElementById('details-drawer')?.hidden,
            activeId: document.activeElement?.id,
          };
        });
        assert.equal(escInsideOverDrawer.menuHidden, true, `${v.name}: Escape inside More closes #more-menu first`);
        assert.equal(escInsideOverDrawer.expanded, 'false', `${v.name}: Escape inside More resets aria-expanded`);
        assert.equal(escInsideOverDrawer.drawerHidden, false, `${v.name}: Escape inside More keeps Connection details open`);
        assert.equal(escInsideOverDrawer.activeId, 'more-toggle', `${v.name}: Escape inside More returns focus to #more-toggle`);
        assert.equal(escInsideOverDrawer.leaked, false, `${v.name}: Escape inside More over drawer is consumed`);

        //    Same order with focus returned to #more-toggle via Shift+Tab while More stays open:
        await page.keyboard.press('Enter');
        await menu.waitFor({ state: 'visible' });
        await page.keyboard.press('Shift+Tab');
        assert.equal(await page.evaluate(() => document.activeElement?.id), 'more-toggle', `${v.name}: Shift+Tab returns to #more-toggle`);
        await page.keyboard.press('Escape');
        assert.equal(await menu.isHidden(), true, `${v.name}: Escape from #more-toggle closes #more-menu first`);
        assert.equal(await page.locator('#details-drawer').isVisible(), true, `${v.name}: Escape from #more-toggle keeps Connection details open`);
        assert.equal(await page.evaluate(() => document.activeElement?.id), 'more-toggle', `${v.name}: Escape from #more-toggle keeps focus on trigger`);

        //    (a8.1) Holding Escape (real repeated keydowns before keyup) with More above Connection details
        //    must close ONLY More, return/keep focus on #more-toggle, consume every repeat before keyup,
        //    keep Connection details open, and still let a fresh Escape after keyup close Connection details.
        for (const origin of ['menu', 'toggle']) {
          await page.keyboard.press('Enter');
          await menu.waitFor({ state: 'visible' });
          if (origin === 'toggle') {
            await page.keyboard.press('Shift+Tab');
            assert.equal(await page.evaluate(() => document.activeElement?.id), 'more-toggle',
              `${v.name} (held ${origin}): Shift+Tab returns to #more-toggle`);
          } else {
            assert.equal(await page.evaluate(() => document.activeElement?.id), 'reconnect',
              `${v.name} (held ${origin}): keyboard open focuses #reconnect`);
          }
          assert.equal(await page.locator('#details-drawer').isVisible(), true,
            `${v.name} (held ${origin}): Connection details stays open behind More`);
          await page.evaluate(() => {
            window.__escHeldCaptured = [];
            window.__escHeldLeaked = [];
            window.__escHeldCapFn = e => {
              if (e.key === 'Escape') {
                window.__escHeldCaptured.push({ type: e.type, repeat: e.repeat, trusted: e.isTrusted });
              }
            };
            window.__escHeldLeakFn = e => {
              if (e.key === 'Escape') {
                window.__escHeldLeaked.push({ type: e.type, repeat: e.repeat });
              }
            };
            window.addEventListener('keydown', window.__escHeldCapFn, true);
            window.addEventListener('keyup', window.__escHeldCapFn, true);
            window.addEventListener('keydown', window.__escHeldLeakFn);
            window.addEventListener('keyup', window.__escHeldLeakFn);
          });
          let heldDown = false;
          try {
            heldDown = true;
            await page.keyboard.down('Escape');
            await page.keyboard.down('Escape');
            await page.keyboard.down('Escape');
            const duringHold = await page.evaluate(() => ({
              captured: window.__escHeldCaptured.slice(),
              leaked: window.__escHeldLeaked.slice(),
              menuHidden: document.getElementById('more-menu')?.hidden,
              expanded: document.getElementById('more-toggle')?.getAttribute('aria-expanded'),
              drawerHidden: document.getElementById('details-drawer')?.hidden,
              activeId: document.activeElement?.id,
            }));
            assert.deepEqual(
              duringHold.captured,
              [
                { type: 'keydown', repeat: false, trusted: true },
                { type: 'keydown', repeat: true, trusted: true },
                { type: 'keydown', repeat: true, trusted: true },
              ],
              `${v.name} (held ${origin}): real repeated Escape keydowns fired before keyup`,
            );
            assert.deepEqual(duringHold.leaked, [], `${v.name} (held ${origin}): initial and repeated Escape keydowns consumed`);
            assert.equal(duringHold.menuHidden, true, `${v.name} (held ${origin}): holding Escape closes #more-menu`);
            assert.equal(duringHold.expanded, 'false', `${v.name} (held ${origin}): holding Escape resets aria-expanded`);
            assert.equal(duringHold.drawerHidden, false, `${v.name} (held ${origin}): repeated Escape before keyup keeps Connection details open`);
            assert.equal(duringHold.activeId, 'more-toggle', `${v.name} (held ${origin}): holding Escape returns focus to #more-toggle`);

            await page.keyboard.up('Escape');
            heldDown = false;
            const afterRelease = await page.evaluate(() => ({
              captured: window.__escHeldCaptured.slice(),
              leaked: window.__escHeldLeaked.slice(),
              drawerHidden: document.getElementById('details-drawer')?.hidden,
              activeId: document.activeElement?.id,
            }));
            assert.equal(afterRelease.captured.at(-1)?.type, 'keyup', `${v.name} (held ${origin}): Escape keyup observed`);
            assert.deepEqual(afterRelease.leaked, [], `${v.name} (held ${origin}): Escape keyup consumed`);
            assert.equal(afterRelease.drawerHidden, false, `${v.name} (held ${origin}): keyup keeps Connection details open`);
            assert.equal(afterRelease.activeId, 'more-toggle', `${v.name} (held ${origin}): keyup keeps focus on #more-toggle`);
          } finally {
            if (heldDown) { await page.keyboard.up('Escape').catch(() => {}); }
            await page.evaluate(() => {
              window.removeEventListener('keydown', window.__escHeldCapFn, true);
              window.removeEventListener('keyup', window.__escHeldCapFn, true);
              window.removeEventListener('keydown', window.__escHeldLeakFn);
              window.removeEventListener('keyup', window.__escHeldLeakFn);
            });
          }
        }

        //    Fresh Escape after keyup (with More closed) applies the document drawer Escape shortcut and closes Connection details.
        await page.keyboard.press('Escape');
        assert.equal(await page.locator('#details-drawer').isHidden(), true, `${v.name}: fresh Escape after keyup closes Connection details`);

        // (a10.1) Release Escape in another tab so the viewer never sees keyup for the first press.
        await moreBtn.click();
        await menu.locator('#details-open').click();
        await moreBtn.focus();
        await page.keyboard.press('Enter');
        await menu.waitFor({ state: 'visible' });
        const outside = await context.newPage();
        const keys = await context.newCDPSession(page);
        try {
          await page.bringToFront();
          await page.evaluate(() => {
            window.__escapeKeyupSeen = false;
            window.addEventListener('keyup', e => { window.__escapeKeyupSeen = e.key === 'Escape'; }, { capture: true, once: true });
          });
          // CDP delivers a trusted keydown without leaving Escape pressed in this tab's Playwright keyboard.
          await keys.send('Input.dispatchKeyEvent', { type: 'rawKeyDown', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 });
          assert.equal(await menu.isHidden(), true, `${v.name}: first Escape closes More`);
          assert.equal(await page.locator('#details-drawer').isVisible(), true, `${v.name}: first Escape leaves Connection details open`);

          await outside.bringToFront();
          await outside.evaluate(() => window.addEventListener('keyup', e => { window.__releasedEscape = e.key === 'Escape' && e.isTrusted; }, { once: true }));
          await outside.keyboard.up('Escape');
          assert.equal(await outside.evaluate(() => window.__releasedEscape), true, `${v.name}: trusted Escape keyup reaches the other tab`);
          await page.bringToFront();
          assert.equal(await page.evaluate(() => window.__escapeKeyupSeen), false, `${v.name}: viewer never received that Escape keyup`);

          await page.evaluate(() => window.addEventListener('keydown', e => {
            window.__freshEscape = { key: e.key, repeat: e.repeat, trusted: e.isTrusted };
          }, { capture: true, once: true }));
          await page.keyboard.press('Escape');
          assert.deepEqual(await page.evaluate(() => window.__freshEscape), { key: 'Escape', repeat: false, trusted: true });
          assert.equal(await page.locator('#details-drawer').isHidden(), true,
            `${v.name}: fresh Escape after release in another tab closes Connection details`);
        } finally {
          await keys.detach();
          await outside.close();
        }

        //    Order B (pointer More over focused Connection details -> Escape originates OUTSIDE More):
        //    Escape preserves the focused overlay's drawer Escape behavior without stealing focus to #more-toggle.
        await moreBtn.click();
        await menu.waitFor({ state: 'visible' });
        await menu.locator('#details-open').click();
        await page.locator('#details-drawer').waitFor({ state: 'visible' });
        await page.locator('#details-drawer [data-drawer-close]').focus();
        await moreBtn.click();
        await menu.waitFor({ state: 'visible' });
        assert.equal(await page.evaluate(() => document.getElementById('details-drawer')?.contains(document.activeElement)), true,
          `${v.name}: pointer More leaves focus inside Connection details`);
        await page.keyboard.press('Escape');
        const escOutsideOverDrawer = await page.evaluate(() => ({
          menuHidden: document.getElementById('more-menu')?.hidden,
          expanded: document.getElementById('more-toggle')?.getAttribute('aria-expanded'),
          drawerHidden: document.getElementById('details-drawer')?.hidden,
          activeId: document.activeElement?.id || null,
        }));
        assert.equal(escOutsideOverDrawer.drawerHidden, true, `${v.name}: Escape outside More closes focused Connection details`);
        assert.equal(escOutsideOverDrawer.menuHidden, true, `${v.name}: Escape outside More also dismisses #more-menu`);
        assert.equal(escOutsideOverDrawer.expanded, 'false', `${v.name}: Escape outside More resets aria-expanded`);
        assert.notEqual(escOutsideOverDrawer.activeId, 'more-toggle', `${v.name}: Escape outside More must not steal focus to #more-toggle`);

        //    Native keyboard Tab inside More stays intact.
        await moreBtn.focus();
        await page.keyboard.press('Enter');
        await menu.waitFor({ state: 'visible' });
        await page.keyboard.press('Tab');
        assert.equal(await page.evaluate(() => document.activeElement?.id), v.secondItemId,
          `${v.name}: native Tab still moves sequentially inside #more-menu`);
        await page.keyboard.press('Escape');

        assert.equal(srv.deferredMoreApiCalls, 0, `${v.name}: must never request /api/topbar/more`);
        assert.deepEqual(diagnostics.all(), [], `${v.name}: zero diagnostics`);
      } finally {
        await context.close();
      }
    }
  } finally {
    await srv.close();
  }
}

// (a6.2) Overflowing More scroll visibility at 640x320 for BOTH Browser (/browser) and Phone (/phone):
// Arrow/Home/End focus and keyboard reopening keep focus visibly within overflowing #more-menu
// (including with the prior scroll position near the bottom) without scrolling the page or screen.
async function testViewerMoreA62OverflowScroll(browser) {
  const srv = await startFixtureServer();
  const report = {};
  try {
    const variants = [
      { name: 'browser', route: '/browser', legacy: false, toggleSel: '#browser-topbar #more-toggle' },
    ];
    for (const v of variants) {
      const { context, page, diagnostics } = await openRoute(browser, srv.base, v.route, [640, 320], { legacy: v.legacy });
      try {
        const moreBtn = page.locator(v.toggleSel);
        const menu = page.locator('#more-menu');
        const measureFocusInMenu = () => page.evaluate(() => {
          const m = document.getElementById('more-menu');
          const active = document.activeElement;
          const mr = m.getBoundingClientRect();
          const ar = active.getBoundingClientRect();
          const screen = document.getElementById('screen');
          const main = document.getElementById('main');
          return {
            activeId: active.id || null,
            activeKey: active.dataset?.moreKey || null,
            inMenu: m.contains(active),
            scrollHeight: m.scrollHeight,
            clientHeight: m.clientHeight,
            scrollTop: m.scrollTop,
            maxScroll: Math.max(0, m.scrollHeight - m.clientHeight),
            menuTop: mr.top,
            menuBottom: mr.bottom,
            itemTop: ar.top,
            itemBottom: ar.bottom,
            visibleInMenu: ar.top >= mr.top - 0.5 && ar.bottom <= mr.bottom + 0.5,
            windowScrollX: window.scrollX,
            windowScrollY: window.scrollY,
            docScrollTop: document.scrollingElement?.scrollTop || 0,
            screenScrollTop: screen?.scrollTop || 0,
            mainScrollTop: main?.scrollTop || 0,
          };
        });
        const assertVisibleNoPageScroll = (m, label) => {
          assert.equal(m.inMenu, true, `${v.name} (${label}): focus inside #more-menu`);
          assert.ok(m.scrollHeight > m.clientHeight, `${v.name} (${label}): #more-menu overflows at 640x320 (${m.scrollHeight} <= ${m.clientHeight})`);
          assert.equal(m.visibleInMenu, true,
            `${v.name} (${label}): focused item [${m.itemTop.toFixed(1)}, ${m.itemBottom.toFixed(1)}] must stay inside #more-menu [${m.menuTop.toFixed(1)}, ${m.menuBottom.toFixed(1)}] (scrollTop=${m.scrollTop})`);
          assert.equal(m.windowScrollX, 0, `${v.name} (${label}): window.scrollX untouched`);
          assert.equal(m.windowScrollY, 0, `${v.name} (${label}): window.scrollY untouched`);
          assert.equal(m.docScrollTop, 0, `${v.name} (${label}): document scrollTop untouched`);
          assert.equal(m.screenScrollTop, 0, `${v.name} (${label}): #screen scrollTop untouched`);
          assert.equal(m.mainScrollTop, 0, `${v.name} (${label}): #main scrollTop untouched`);
        };

        // 1. Open via keyboard -> first item visible at top of overflowing More
        await moreBtn.focus();
        await page.keyboard.press('Enter');
        await menu.waitFor({ state: 'visible' });
        const openState = await measureFocusInMenu();
        assert.equal(openState.activeId, 'reconnect', `${v.name}: keyboard open focuses #reconnect`);
        assertVisibleNoPageScroll(openState, 'initial open');

        // 2. End scrolls inside #more-menu so last item (Machine) is visibly within #more-menu
        await page.keyboard.press('End');
        const endState = await measureFocusInMenu();
        assert.equal(endState.activeKey, 'machine', `${v.name}: End focuses machine`);
        assert.ok(endState.scrollTop > 0, `${v.name}: End scrolled inside #more-menu (scrollTop=${endState.scrollTop})`);
        assertVisibleNoPageScroll(endState, 'End');

        // 3. ArrowUp steps upward keeping focus visibly within #more-menu
        await page.keyboard.press('ArrowUp');
        const upState = await measureFocusInMenu();
        assert.equal(upState.activeKey, 'passwords', `${v.name}: ArrowUp moves to passwords`);
        assertVisibleNoPageScroll(upState, 'ArrowUp from End');

        // 4. Home jumps back to #reconnect and scrolls #more-menu back to top
        await page.keyboard.press('Home');
        const homeState = await measureFocusInMenu();
        assert.equal(homeState.activeId, 'reconnect', `${v.name}: Home focuses #reconnect`);
        assert.equal(homeState.scrollTop, 0, `${v.name}: Home scrolls #more-menu back to top`);
        assertVisibleNoPageScroll(homeState, 'Home');

        // 5. ArrowDown stepping through every item keeps each focused item visibly inside #more-menu
        const itemCount = await page.evaluate(() => {
          const m = document.getElementById('more-menu');
          return [...m.querySelectorAll('button:not(:disabled):not([hidden]), a[href]:not([hidden])')]
            .filter(el => !el.closest('[hidden]') && getComputedStyle(el).display !== 'none').length;
        });
        for (let i = 1; i < itemCount; i++) {
          await page.keyboard.press('ArrowDown');
          const step = await measureFocusInMenu();
          assertVisibleNoPageScroll(step, `ArrowDown #${i}`);
        }
        const atBottom = await measureFocusInMenu();
        assert.equal(atBottom.activeKey, 'machine', `${v.name}: stepped ArrowDown reaches machine`);
        assert.ok(atBottom.scrollTop > 0, `${v.name}: stepping down scrolled #more-menu`);

        // 6. Wrapping ArrowDown from bottom returns to #reconnect visibly at top; ArrowUp wraps to bottom visibly
        await page.keyboard.press('ArrowDown');
        const wrapTop = await measureFocusInMenu();
        assert.equal(wrapTop.activeId, 'reconnect', `${v.name}: ArrowDown wraps to #reconnect`);
        assertVisibleNoPageScroll(wrapTop, 'wrap to top');
        await page.keyboard.press('ArrowUp');
        const wrapBottom = await measureFocusInMenu();
        assert.equal(wrapBottom.activeKey, 'machine', `${v.name}: ArrowUp wraps to machine`);
        assert.ok(wrapBottom.scrollTop > 0, `${v.name}: wrap to bottom scrolled #more-menu`);
        assertVisibleNoPageScroll(wrapBottom, 'wrap to bottom');

        // 7. Prior scroll position near the bottom + keyboard ArrowDown from trigger (while open)
        await moreBtn.focus();
        await page.evaluate(() => {
          const m = document.getElementById('more-menu');
          m.scrollTop = m.scrollHeight;
        });
        assert.ok(await menu.evaluate(m => m.scrollTop > 0), `${v.name}: #more-menu scrolled near bottom before trigger ArrowDown`);
        await page.keyboard.press('ArrowDown');
        const fromTriggerDown = await measureFocusInMenu();
        assert.equal(fromTriggerDown.activeId, 'reconnect', `${v.name}: ArrowDown from trigger focuses #reconnect`);
        assertVisibleNoPageScroll(fromTriggerDown, 'ArrowDown from trigger with bottom scroll');

        // 8. Close with prior scroll near bottom, then keyboard reopen (both native and with preserved prior scrollTop)
        await page.keyboard.press('End');
        const priorScroll = await menu.evaluate(m => m.scrollTop);
        assert.ok(priorScroll > 0, `${v.name}: prior scroll position near bottom (${priorScroll})`);
        await page.keyboard.press('Escape');
        assert.equal(await menu.isHidden(), true, `${v.name}: Escape closes #more-menu`);
        assert.equal(await page.evaluate(() => document.activeElement?.id), 'more-toggle');
        await page.keyboard.press('Enter');
        await menu.waitFor({ state: 'visible' });
        const reopenNative = await measureFocusInMenu();
        assert.equal(reopenNative.activeId, 'reconnect', `${v.name}: keyboard reopen focuses #reconnect`);
        assertVisibleNoPageScroll(reopenNative, 'keyboard reopen');

        //    Also prove active scroll recovery on keyboard reopen even if prior scrollTop is preserved across hidden toggle
        await page.keyboard.press('Escape');
        await page.evaluate((savedTop) => {
          const m = document.getElementById('more-menu');
          const desc = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'hidden');
          Object.defineProperty(m, 'hidden', {
            configurable: true,
            get() { return desc.get.call(this); },
            set(val) {
              desc.set.call(this, val);
              if (!val) { this.scrollTop = savedTop; }
            },
          });
        }, priorScroll);
        await page.keyboard.press('Enter');
        await menu.waitFor({ state: 'visible' });
        const reopenPreserved = await measureFocusInMenu();
        assert.equal(reopenPreserved.activeId, 'reconnect', `${v.name}: keyboard reopen with preserved scroll focuses #reconnect`);
        assert.equal(reopenPreserved.scrollTop, 0, `${v.name}: keyboard reopen scrolls preserved bottom scrollTop back to top`);
        assertVisibleNoPageScroll(reopenPreserved, 'keyboard reopen with preserved bottom scroll');
        await page.evaluate(() => { delete document.getElementById('more-menu').hidden; });

        report[v.name] = {
          scrollHeight: openState.scrollHeight,
          clientHeight: openState.clientHeight,
          endScrollTop: endState.scrollTop,
          reopenScrollTop: reopenPreserved.scrollTop,
        };
        assert.deepEqual(diagnostics.all(), [], `${v.name} a6.2: zero diagnostics`);
      } finally {
        await context.close();
      }
    }
    return report;
  } finally {
    await srv.close();
  }
}

// (a6.3) Compact legacy Phone icon-only More has exactly one tooltip presenter on hover (#bar-tip, no duplicate native title),
// keeps its accessible name, and has no redundant tooltip when the visible label is shown at normal width.
// Also verifies Browser (#more-toggle) at compact (<=1279px) and normal (>=1280px) widths.
async function testViewerMoreA63TooltipPresenters(browser) {
  const srv = await startFixtureServer();
  const report = {};
  try {
    // 1. Phone (/phone, shared template): .utb-more keeps accessible name with zero duplicate/native tooltips across widths
    {
      const { context, page, diagnostics } = await openRoute(browser, srv.base, '/phone', [800, 600], { legacy: false });
      try {
        const inspectPhoneMore = async () => {
          const moreBtn = page.locator('.utb .utb-more');
          const box = await moreBtn.boundingBox();
          assert.ok(box && box.width > 0 && box.height > 0, 'phone: .utb-more visible');
          await page.mouse.move(box.x + box.width / 2 - 2, box.y + box.height / 2);
          await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2, { steps: 3 });
          const hovered = await page.evaluate(() => {
            const btn = document.querySelector('.utb .utb-more');
            const tip = document.getElementById('tip');
            const lbl = btn.querySelector('.lbl');
            const lblVisible = Boolean(lbl && getComputedStyle(lbl).display !== 'none');
            const tipVisible = Boolean(tip && !tip.hidden && getComputedStyle(tip).display !== 'none');
            const titleAttr = btn.getAttribute('title');
            return {
              ariaLabel: btn.getAttribute('aria-label'),
              titleAttr,
              dataTip: btn.getAttribute('data-tip'),
              lblVisible,
              tipVisible,
              presenters: Number(Boolean(titleAttr)) + Number(tipVisible),
            };
          });
          await page.mouse.move(5, 300);
          return hovered;
        };

        const compact800 = await inspectPhoneMore();
        assert.equal(compact800.ariaLabel, 'More', 'phone 800: keeps accessible name');
        assert.equal(compact800.lblVisible, false, 'phone 800: icon-only More');
        assert.equal(compact800.titleAttr, null, 'phone 800: no native title');
        assert.equal(compact800.dataTip, null, 'phone 800: no redundant data-tip');
        assert.equal(compact800.presenters, 0, 'phone 800: no duplicate tooltip presenters');

        await page.setViewportSize({ width: 1280, height: 800 });
        await page.waitForFunction(() => innerWidth === 1280);
        const normal1280 = await inspectPhoneMore();
        assert.equal(normal1280.ariaLabel, 'More', 'phone 1280: keeps accessible name');
        assert.equal(normal1280.lblVisible, true, 'phone 1280: visible More label shown');
        assert.equal(normal1280.titleAttr, null, 'phone 1280: no native title with visible label');
        assert.equal(normal1280.tipVisible, false, 'phone 1280: no redundant #tip with visible label');
        assert.equal(normal1280.presenters, 0, 'phone 1280: zero tooltip presenters when visible label is shown');

        report.phone = {
          compact800Presenters: compact800.presenters,
          normal1280Presenters: normal1280.presenters,
        };
        assert.deepEqual(diagnostics.all(), [], 'phone a6.3: zero diagnostics');
      } finally {
        await context.close();
      }
    }

    // 2. Browser (/browser): compact (800x600 <= 1279px) vs normal (1280x800)
    {
      const { context, page, diagnostics } = await openRoute(browser, srv.base, '/browser', [800, 600], { legacy: false });
      try {
        const inspectBrowserMore = async (compact) => {
          const moreBtn = page.locator('#browser-topbar #more-toggle');
          const box = await moreBtn.boundingBox();
          await page.mouse.move(box.x + box.width / 2 - 2, box.y + box.height / 2);
          await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2, { steps: 3 });
          if (compact) await page.locator('#tip').waitFor({ state: 'visible' });
          const hovered = await page.evaluate(() => {
            const btn = document.getElementById('more-toggle');
            const tip = document.getElementById('tip');
            const barTip = document.getElementById('bar-tip');
            const lbl = btn.querySelector('.lbl');
            const lblVisible = Boolean(lbl && getComputedStyle(lbl).display !== 'none');
            const tipVisible = Boolean(tip && !tip.hidden && getComputedStyle(tip).display !== 'none');
            const titleAttr = btn.getAttribute('title');
            return {
              ariaLabel: btn.getAttribute('aria-label'),
              titleAttr,
              dataTip: btn.getAttribute('data-tip'),
              lblVisible,
              tipVisible,
              tipText: tip?.textContent || '',
              presenters: Number(Boolean(titleAttr)) + Number(tipVisible) + Number(Boolean(barTip && !barTip.hidden)),
            };
          });
          await page.mouse.move(5, 300);
          return hovered;
        };

        const compact800 = await inspectBrowserMore(true);
        assert.equal(compact800.ariaLabel, 'More', 'browser 800: keeps accessible name');
        assert.equal(compact800.lblVisible, false, 'browser 800: icon-only More');
        assert.equal(compact800.titleAttr, null, 'browser 800: no native title');
        assert.equal(compact800.dataTip, 'More', 'browser 800: kit data-tip set when icon-only');
        assert.equal(compact800.tipVisible, true, 'browser 800: shared #tip visible on hover');
        assert.equal(compact800.tipText, 'More', 'browser 800: shared #tip text is More');
        assert.equal(compact800.presenters, 1, 'browser 800: exactly one tooltip presenter on hover');

        await page.setViewportSize({ width: 1280, height: 800 });
        await page.waitForFunction(() => innerWidth === 1280);
        const normal1280 = await inspectBrowserMore(false);
        assert.equal(normal1280.ariaLabel, 'More', 'browser 1280: keeps accessible name');
        assert.equal(normal1280.lblVisible, true, 'browser 1280: visible More label shown');
        assert.equal(normal1280.titleAttr, null, 'browser 1280: no native title');
        assert.equal(normal1280.dataTip, null, 'browser 1280: no redundant data-tip');
        assert.equal(normal1280.tipVisible, false, 'browser 1280: no redundant shared #tip');
        assert.equal(normal1280.presenters, 0, 'browser 1280: zero tooltip presenters');

        report.browser = {
          compact800Presenters: compact800.presenters,
          normal1280Presenters: normal1280.presenters,
        };
        assert.deepEqual(diagnostics.all(), [], 'browser a6.3: zero diagnostics');
      } finally {
        await context.close();
      }
    }
    return report;
  } finally {
    await srv.close();
  }
}

async function testMoreMenuState(browser) {
  const srv = await startFixtureServer();
  try {
    // Open the Dashboard More menu at 1024 px.
    const liveCtx = await createGuardedContext(browser, srv.base, {
      viewport: { width: 1024, height: 768 }, colorScheme: 'dark', reducedMotion: 'reduce',
    });
    await liveCtx.addInitScript(frozenClockScript(FIXTURE_CLOCK));
    const livePage = await liveCtx.newPage();
    const liveDiag = attachPageDiagnostics(livePage);
    await livePage.goto(srv.base + '/', { waitUntil: 'load' });
    await waitForPageReady(livePage);
    await livePage.locator('.utb .utb-more').click();
    const liveMenu = livePage.locator('.utb .utb-menu');
    await liveMenu.waitFor({ state: 'visible' });
    assert.equal(await liveMenu.locator('small').count(), 0, '1.A-menu live menu intentionally omits deferred badges');
    assert.equal(srv.deferredMoreApiCalls, 0, 'More menu must not request /api/topbar/more');
    assert.deepEqual(liveDiag.all(), [], '1.A-menu live diagnostics clean');
    await liveCtx.close();
    return { deferredBadgeCount: 0, deferredApiCalls: srv.deferredMoreApiCalls };
  } finally {
    await srv.close();
  }
}

const { chromium } = loadPlaywright();
const browser = await chromium.launch({ executablePath: chromiumExecutable(), headless: true });
try {
  await testRouteCoverage(browser);
  await testSharedMoreKeyboardFocusAndEscape(browser);
  await testViewerMoreA46BothVariants(browser);
  const a62OverflowScroll = await testViewerMoreA62OverflowScroll(browser);
  const a63Tooltips = await testViewerMoreA63TooltipPresenters(browser);
  const menuState = await testMoreMenuState(browser);
  console.log(JSON.stringify({ ok: true, a62OverflowScroll, a63Tooltips, moreMenuState: menuState }));
} finally {
  await browser.close();
}
