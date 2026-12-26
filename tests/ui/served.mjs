import assert from 'node:assert/strict';
import { compactFrameProbe } from './compact-layout.mjs';
import { attachPageDiagnostics, chromiumExecutable, createGuardedContext, loadPlaywright } from './harness.mjs';
import { checkPageAlignment } from './live-alignment.mjs';

const screens = [[1440, 900], [750, 665], [411, 793], [390, 844]];
const frameProbe = compactFrameProbe({ servedPage: true });

function viewerName(instance, route) {
  if (instance === 'main' && route === '/browser') return 'Browser';
  return null;
}

// This server deliberately has no live streams or phone controller.
function expectedStreamBlock(instance, route, origin, fault) {
  const match = /^blocked WebSocket request: (\S+) \(WebSockets disabled per L3\)$/.exec(fault);
  if (!match) return false;
  const url = new URL(match[1]);
  if (url.origin !== origin.replace(/^http:/, 'ws:') || url.search) return false;
  if (viewerName(instance, route)) return ['/ws/events', '/ws/vnc'].includes(url.pathname);
  // Passwords shares the private status feed.
  return url.pathname === '/ws/events' && (
    /^\/passwords(?:\/|$)/.test(route)
  );
}

function fixtureHttpFailure(instance, route, origin, url, status) {
  if (instance !== 'main' || !url || status !== 405 || !/^\/phone(?:\/|$)/.test(route)) return false;
  const resource = new URL(url);
  return resource.origin === origin && resource.pathname === '/api/phone' && !resource.search;
}

function expectedFixtureConsole(instance, route, origin, message) {
  const text = message.text();
  const http = /^Failed to load resource: the server responded with a status of (404|405) \(/.exec(text);
  if (http) return fixtureHttpFailure(instance, route, origin, message.location().url, Number(http[1]));
  const viewer = viewerName(instance, route);
  return !!viewer && text.startsWith(`the ${viewer} viewer did not start Error: Raw channel missing property: send\n`);
}

export async function checkServedLayout(page, width, height) {
  await page.locator('html[data-ready="1"]').waitFor({ timeout: 7000 });
  const frame = await page.locator('[data-page-root]').evaluate((root, width) => {
    const frame = document.body;
    const previous = [frame.getAttribute('data-frame'), root.getAttribute('data-w')];
    frame.dataset.frame = location.pathname;
    root.dataset.w = width;
    return previous;
  }, width);
  try {
    await page.evaluate(() => document.fonts.ready);
    const layout = await page.evaluate(`(${frameProbe})({ rootSel: 'html', compact: true, VPH: {${width}: ${height}} })`);
    assert.equal(layout.n.frames, 1, 'the carried layout probe must measure the served frame');
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    if (overflow > 1) layout.faults.push(`document overflows horizontally by ${overflow}px`);
    return layout.faults;
  } finally {
    await page.locator('[data-page-root]').evaluate((root, [frame, width]) => {
      for (const [node, attribute, value] of [[document.body, 'data-frame', frame], [root, 'data-w', width]]) {
        if (value === null) node.removeAttribute(attribute);
        else node.setAttribute(attribute, value);
      }
    }, frame);
  }
}

const targets = JSON.parse(process.argv[2]);
const { chromium } = loadPlaywright();
const browser = await chromium.launch({ executablePath: chromiumExecutable() });
const faults = [];
try {
  for (const { origin, routes, priorityLabel, instance } of targets) {
    // The sizes share nothing: each has its own context, pages and diagnostics.
    const sizes = await Promise.allSettled(screens.map(async ([width, height]) => {
      const touch = width < 900;
      const originViolations = [];
      let activeRoute;
      const context = await createGuardedContext(browser, origin, {
        viewport: { width, height }, isMobile: touch, hasTouch: touch, colorScheme: 'dark', reducedMotion: 'reduce',
      }, {
        onViolation: fault => {
          if (!expectedStreamBlock(instance, activeRoute, origin, fault)) originViolations.push(fault);
        },
      });
      try {
        for (const route of routes) {
          activeRoute = route;
          const page = await context.newPage();
          originViolations.length = 0;
          const evidenceBookmark = route.startsWith('/files/evidence/');
          const evidencePathStatuses = [];
          if (evidenceBookmark) page.on('response', response => {
            const url = new URL(response.url());
            if (url.pathname === '/api/evidence/file' && url.searchParams.has('path')) {
              evidencePathStatuses.push(response.status());
            }
          });
          const diagnostics = attachPageDiagnostics(page, {
            originViolations,
            ignoreConsole: message => expectedFixtureConsole(instance, route, origin, message),
            ignoreResponse: response => fixtureHttpFailure(instance, route, origin, response.url(), response.status()),
          });
          const label = `${instance} ${route} at ${width}×${height}`;
          try {
            const response = await page.goto(origin + route, { waitUntil: 'domcontentloaded', timeout: 10000 });
            assert.equal(response.status(), 200);
            if (evidenceBookmark) {
              await page.locator('#evidence-preview-body', { hasText: 'Fixture evidence' }).waitFor({ timeout: 7000 });
              await page.locator('[data-evidence-id][aria-pressed="true"]', { hasText: 'reading.txt' }).waitFor({ timeout: 7000 });
              assert.deepEqual(evidencePathStatuses, [200]);
            }
            const layout = await checkServedLayout(page, width, height);
            const alignment = await checkPageAlignment(page);
            faults.push(...[...layout, ...alignment.faults].map(fault => `${label}: ${fault}`));
            if (priorityLabel && ['/', '/agents'].includes(route)) {
              const priority = page.locator('[data-priority-queue] li b').first();
              assert.equal(await priority.textContent({ timeout: 5000 }), priorityLabel);
            }
          } catch (error) {
            faults.push(`${label}: ${error.message}`);
          } finally {
            faults.push(...diagnostics.all().map(fault => `${label}: ${fault}`));
            await page.close();
          }
        }
      } finally {
        await context.close();
      }
    }));
    for (const size of sizes) if (size.status === 'rejected') throw size.reason;
  }
} finally {
  await browser.close();
}
assert.deepEqual(faults, []);
