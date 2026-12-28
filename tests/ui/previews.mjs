import assert from 'node:assert/strict';
import { compactTouchLayout } from './compact-layout.mjs';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import {
  ASSERTED_SCREENS, assertInformativeTooltips, attachPageDiagnostics, chromiumExecutable,
  createGuardedContext, FIXTURE_CLOCK, FIXTURE_VERSION,
  frozenClockScript, loadPlaywright, waitForPageReady,
} from './harness.mjs';

const [origin, scenario, previewDomain = 'dev.example.com', projectDomain = 'example.com'] = process.argv.slice(2);
const prHost = `pr-41.${previewDomain}`;
const list = '/previews';
const detail = list + '/app-pr41';
const maxId = 'p' + '0123456789'.repeat(3) + 'abcdefghi';
const maxHost = 'h' + '0123456789'.repeat(6) + `ab.${previewDomain}`;
const maxProject = 'Repo' + '0123456789'.repeat(7) + 'abcdef';
const boundaryDetail = list + '/' + maxId;
const query = '?fixture=' + FIXTURE_VERSION;
const viewports = {
  wide: [[3440, 1440], [2560, 1440], [1920, 1080]],
  middle: [[1440, 900], [1024, 768], [768, 1024]],
  narrow: [[750, 665], [411, 793], [390, 844]],
};
const touchWidths = new Set([768, 750, 411, 390]);
const { chromium } = loadPlaywright();
const browser = await chromium.launch({ executablePath: chromiumExecutable() });

async function open(width, height, path, exerciseClock = false, unavailable = false) {
  const touch = touchWidths.has(width);
  const violations = [];
  const context = await createGuardedContext(browser, origin, {
    viewport: { width, height }, colorScheme: 'dark', reducedMotion: 'reduce',
    hasTouch: touch, isMobile: touch, deviceScaleFactor: 1,
  }, { onViolation: violation => violations.push(violation) });
  if (exerciseClock) {
    await context.clock.install({ time: FIXTURE_CLOCK.epochMs });
    await context.clock.pauseAt(FIXTURE_CLOCK.epochMs);
  }
  const page = await context.newPage();
  if (unavailable) {
    await page.route('**/api/status', route => route.fulfill({
      json: { ok: true, stop_control: { available: false, stopped: false } },
    }));
  }
  const diagnostics = attachPageDiagnostics(page, { originViolations: violations });
  if (!exerciseClock) await context.addInitScript(frozenClockScript());
  await page.goto(origin + path + query);
  if (exerciseClock) {
    await page.evaluate(() => document.fonts.ready);
    await page.locator('html[data-ready="1"]').waitFor();
    await assertInformativeTooltips(page);
  } else {
    await waitForPageReady(page);
  }
  return { context, page, diagnostics, touch };
}

async function alignment(page, frame) {
  // Reuse the pinned C25 ink/geometry sweep on the live DOM. Only the frame markers are test-provided.
  const source = readFileSync(new URL('./align-check.mjs', import.meta.url), 'utf8');
  const sweep = source.match(/const SWEEP = (\(opts = \{\}\) => \{[\s\S]+?)\n\};/)?.[1];
  const boxes = source.match(/async function readBoxes([\s\S]+?)\n\}\n/)?.[1];
  assert.ok(sweep && boxes, 'pinned alignment checker entry points');
  await page.evaluate(label => {
    document.documentElement.id = 'app';
    document.body.dataset.frame = label;
  }, frame);
  const measure = args => page.evaluate('(' + sweep + '\n})(' + JSON.stringify(args) + ')');
  const cdp = await page.context().newCDPSession(page);
  try {
    await cdp.send('DOM.enable');
    await cdp.send('CSS.enable');
    const { root } = await cdp.send('DOM.getDocument', { depth: 0 });
    const tags = await measure({ mode: 'tag' });
    const readBoxes = new Function('return (async function readBoxes' + boxes + '\n})')();
    const measured = await readBoxes(cdp, root, tags);
    const result = await measure({ ...measured, tol: 0.5 });
    assert.ok(result.rows.length > 0, frame + ' has controls in the alignment sweep');
    assert.deepEqual(result.faults, [], frame);

    const { nodeId } = await cdp.send('DOM.querySelector', {
      nodeId: root.nodeId, selector: '.prev-card .btn span',
    });
    const { fonts } = await cdp.send('CSS.getPlatformFontsForNode', { nodeId });
    assert.ok(fonts.some(font => font.isCustomFont && /Source.?Code/i.test(font.familyName)), JSON.stringify(fonts));
  } finally {
    await cdp.detach();
  }
}

async function layout(page, touch, expectedCount = 2) {
  const faults = await page.evaluate(({ isTouch, count }) => {
    const problems = [];
    const check = (condition, message) => { if (!condition) problems.push(message); };
    const root = document.querySelector('[data-page-root]');
    const bar = root.querySelector('[data-topbar]');
    const barRect = bar.getBoundingClientRect();
    check(document.querySelectorAll('[data-page-root]').length === 1, 'page count');
    check(root.querySelectorAll('[data-topbar]').length === 1, 'top-bar count');
    check(barRect.height === 40, 'top-bar height');
    check(root.hasAttribute('data-touch') === isTouch, 'pointer mode');
    check(root.scrollWidth <= root.clientWidth + 1, 'page overflows sideways');
    check(document.querySelectorAll('.prev-card').length === count, 'registry cards');
    check(root.querySelectorAll('[data-prev-drawer]').length === 1, 'detail drawer count');
    check(!root.querySelector('[data-prev-refresh], [data-prev-topbar-count]'), 'Previews uses only the shared bar');
    check(bar.querySelectorAll('.utb-ctl-dd').length === 1, 'shared Control menu present');
    check(bar.querySelectorAll('.utb-stop:not(:disabled)').length === 1, 'controller-backed Stop present');
    check(bar.querySelectorAll('.utb-more').length === 1, 'shared top-bar More control present');

    const tabs = root.querySelector('nav[aria-label="Work views"]');
    const selectedTabCnt = tabs?.querySelector('a[href="/previews"][aria-current="page"] .cnt');
    check(Boolean(selectedTabCnt), 'selected tab count element');
    if (selectedTabCnt) {
      const style = getComputedStyle(selectedTabCnt);
      const rect = selectedTabCnt.getBoundingClientRect();
      const visible = style.display !== 'none' && style.visibility !== 'hidden' && rect.width > 0 && rect.height > 0;
      check(visible === (root.clientWidth >= 600), 'selected tab count follows compact kit layout');
      check(selectedTabCnt.textContent.trim() === String(count), 'selected tab count text: ' + selectedTabCnt.textContent.trim());
    }
    check(tabs?.querySelectorAll('a.sub-tab').length === 7, 'all Workboard tabs are links');
    check(Boolean(tabs?.querySelector('a[href="/system"]')), 'System route is present');
    check(!tabs?.querySelector('a[href="/usage"] .cnt, a[href="/system"] .cnt'), 'unavailable counts are omitted');

    for (const node of root.querySelectorAll('.utb, .prev-card, .prev-top, .prev-host, .prev-page .repo, .drw, .drw-hd, .drw-body, .drw-sec, .prev-ttl, .prev-meta, .prev-page summary')) {
      check(node.scrollWidth <= node.clientWidth + 1, 'clipped ' + node.className);
    }
    const barControls = [...bar.querySelectorAll('a, button')].map(control => ({
      label: control.textContent.trim() || control.getAttribute('aria-label'),
      box: control.getBoundingClientRect(),
    })).filter(({ box }) => box.width && box.height);
    for (const [index, first] of barControls.entries()) {
      for (const second of barControls.slice(index + 1)) {
        const overlapWidth = Math.min(first.box.right, second.box.right) - Math.max(first.box.left, second.box.left);
        const overlapHeight = Math.min(first.box.bottom, second.box.bottom) - Math.max(first.box.top, second.box.top);
        check(overlapWidth <= 1 || overlapHeight <= 1, 'overlapping top-bar items: ' + first.label + ' and ' + second.label);
      }
    }
    const controls = [...root.querySelectorAll('.prev-page a, .prev-page button')].map(control => ({
      label: control.textContent.trim() || control.getAttribute('aria-label'),
      box: control.getBoundingClientRect(),
    })).filter(({ box }) => box.width && box.height);
    for (const [index, first] of controls.entries()) {
      for (const second of controls.slice(index + 1)) {
        const overlapWidth = Math.min(first.box.right, second.box.right) - Math.max(first.box.left, second.box.left);
        const overlapHeight = Math.min(first.box.bottom, second.box.bottom) - Math.max(first.box.top, second.box.top);
        check(overlapWidth <= 1 || overlapHeight <= 1, 'overlapping controls: ' + first.label + ' and ' + second.label);
      }
    }
    for (const part of root.querySelectorAll('.prev-page .badge, .prev-page .st')) {
      const words = part.textContent.trim().split(/\s+/);
      check(words.length <= 4 && getComputedStyle(part).whiteSpace === 'nowrap', 'I8 part wraps: ' + part.textContent);
      const textSibling = [...part.parentElement.childNodes].some(node => node.nodeType === 3 && node.textContent.trim());
      check(!part.closest('p') && !textSibling, 'I8 part inside running text: ' + part.textContent);
    }
    for (const control of root.querySelectorAll('.prev-page .btn, nav[aria-label="Work views"] .sub-tab')) {
      const rect = control.getBoundingClientRect();
      const small = control.classList.contains('sm');
      const drawn = small ? 22 : 24;
      check(rect.height === drawn, 'I11 drawn height: ' + control.className + ' ' + rect.height);
    }
    return problems;
  }, { isTouch: touch, count: expectedCount });
  assert.deepEqual(faults, []);
  if (touch) {
    const compact = await compactTouchLayout(page, { root: '[data-page-root]' });
    assert.ok(compact.n.controls > 0);
    assert.deepEqual(compact.faults, []);
  }
}

async function frameGap(gap) {
  for (const [width, height] of [[1440, 900], [411, 793]]) {
    const { context, page, diagnostics } = await open(width, height, detail);
    try {
      const main = page.getByRole('main', { name: 'Previews' });
      if (gap === 'top-bar') {
        const bar = page.locator('[data-topbar]');
        assert.equal(await bar.locator('.utb-status > span').textContent(), 'Previews · 2 running');
        assert.equal(await bar.locator('[data-prev-topbar-count]').count(), 0);
        const count = bar.locator('.utb-ctl-txt > span:visible');
        assert.match(await count.textContent(), /9 working$/);
        assert.equal(await count.evaluate(el => {
          const text = document.createRange();
          text.selectNodeContents(el.firstChild);
          return text.getClientRects().length;
        }), 1, 'working count fits on one line');
      } else if (gap === 'toolbar') {
        assert.equal(await main.getByRole('button', { name: 'Refresh' }).count(), 0);
        assert.equal(await main.locator('.tbar').count(), 0);
      } else {
        const selected = main.locator('.prev-card.is-sel');
        const host = selected.getByRole('link', { name: prHost, exact: true });
        assert.equal(await host.count(), 1);
        assert.equal(await host.getAttribute('href'), detail);
        assert.ok((await selected.innerText()).replace(/\s+/g, ' ').includes(`ephemeral ${projectDomain} Time left`));
        assert.doesNotMatch(await selected.innerText(), /port|healthy|local running|edge routed/);
        assert.equal(await selected.getByRole('link', { name: `Open preview ${prHost}` }).innerText(), 'Open');

        const drawer = main.locator('[data-prev-drawer]');
        assert.equal(await drawer.locator('.drw-body').locator(':scope > :first-child').innerText(), 'Open the preview');
        const details = drawer.locator('details');
        const summary = details.locator('summary');
        assert.equal(await details.getAttribute('open'), null);
        assert.match(await summary.innerText(), /Technical details\s+port 20014 · public/);
        const health = details.getByText('Health check', { exact: true });
        assert.equal(await health.isVisible(), false);
        await summary.focus();
        await page.keyboard.press('Enter');
        assert.equal(await health.isVisible(), true);
      }
      assert.deepEqual(diagnostics.all(), []);
    } finally {
      await context.close();
    }
  }
}

async function waitForStatusSettled(page) {
  await page.locator('[data-topbar] .utb-status:not([aria-busy="true"])').waitFor();
}

async function behavior({ slowBoard = false } = {}) {
  const { context, page, diagnostics } = await open(1440, 900, detail, true);
  let closed = false;
  let boardRelease = null;
  let boardWait = null;
  let boardEntered = null;
  let boardEnteredResolve = null;
  const armBoardHold = () => {
    if (!slowBoard) return;
    boardWait = new Promise(resolve => { boardRelease = resolve; });
    boardEntered = new Promise(resolve => { boardEnteredResolve = resolve; });
  };
  const releaseBoard = () => {
    const fn = boardRelease;
    boardRelease = null;
    boardWait = null;
    fn?.();
  };
  try {
    let apiHits = 0;
    let slowBoardHits = 0;
    let hold = null;
    let failRead = false;
    await context.route('**/api/previews', async route => {
      apiHits += 1;
      if (failRead) {
        failRead = false;
        await route.abort();
        return;
      }
      if (hold) await hold;
      await route.fallback();
    });
    if (slowBoard) {
      await context.route('**/api/om*', async route => {
        if (new URL(route.request().url()).searchParams.get('view') !== 'now') {
          await route.fallback();
          return;
        }
        slowBoardHits += 1;
        const wait = boardWait;
        const notify = boardEnteredResolve;
        boardEnteredResolve = null;
        notify?.();
        if (wait) await wait;
        if (closed) return;
        await route.fallback();
      });
    }

    const cards = page.locator('.prev-card');
    assert.equal(await cards.count(), 2);
    const firstCard = await cards.nth(0).textContent();
    const secondCard = await cards.nth(1).textContent();
    assert.equal(await cards.nth(0).locator('.prev-host').textContent(), prHost);
    assert.equal(await cards.nth(0).locator('.prev-meta .repo').textContent(), projectDomain);
    assert.match(firstCard, /ending soon/);
    assert.match(firstCard, /40m left of 4h/);
    assert.match(secondCard, /ce-preview-smoke/);
    assert.match(secondCard, /13h left of 24h/);
    assert.match(secondCard, /os/);
    const status = page.locator('[data-topbar] .utb-status');
    assert.match(await status.textContent(), /Previews · 2 running/);

    const bodyText = await page.locator('.prev-page').textContent();
    for (const forbidden of [
      'secret-sentinel-cmd', 'secret-sentinel-cwd', 'secret-sentinel-root',
      '/healthz', 'TLS 64d', 'crash log', 'Answered OK', 'route published',
    ]) {
      assert.equal(bodyText.includes(forbidden), false, 'unexpected text: ' + forbidden);
    }

    const drawer = page.locator('[data-prev-drawer]');
    await drawer.waitFor();
    const summary = drawer.locator('summary');
    const healthDetail = drawer.locator('[data-prev-health-detail]');
    await summary.click();
    const drawerHealth = await healthDetail.innerText();
    assert.match(drawerHealth, /healthy/);
    assert.match(drawerHealth, /running · 16:17/);
    assert.match(drawerHealth, /HTTP 200 · 16:17/);
    assert.match(drawerHealth, /routed · 16:15/);
    assert.equal(await cards.nth(0).locator('[role="progressbar"]').getAttribute('aria-valuenow'), '17');
    assert.equal(await cards.nth(1).locator('[role="progressbar"]').getAttribute('aria-valuenow'), '54');
    assert.equal(await drawer.getByRole('link').getAttribute('href'), `https://${prHost}/`);

    // Detail navigation stays inside the document without reload.
    await page.evaluate(() => { window.previewsDocument = true; });
    await drawer.getByRole('button', { name: 'Close detail' }).click();
    assert.equal(new URL(page.url()).pathname, list);
    await page.getByRole('link', { name: prHost, exact: true }).click();
    assert.equal(new URL(page.url()).pathname, detail);
    assert.equal(await page.evaluate(() => window.previewsDocument), true);
    await page.goBack();
    await drawer.waitFor({ state: 'detached' });

    // The shared cadence does not read a hidden page.
    await page.evaluate(() => Object.defineProperty(document, 'hidden', { configurable: true, value: true }));
    await page.clock.fastForward(60000);
    assert.equal(apiHits, 0, 'a hidden page does not refresh');
    await page.evaluate(() => Reflect.deleteProperty(document, 'hidden'));
    await page.getByRole('link', { name: `ce-preview-smoke.${previewDomain}`, exact: true }).click();
    await summary.click();
    assert.match(await healthDetail.innerText(), /failing since 16:16/);

    let boardTick = 1;
    const waitForBoardTick = async () => {
      boardTick += 1;
      await page.locator('a.sub-tab[href="/system"] .cnt').getByText(String(boardTick), { exact: true })
        .waitFor({ state: 'attached' });
    };

    failRead = true;
    await page.clock.fastForward(30000);
    await status.getByText('Refresh failed · showing last read', { exact: true }).waitFor();
    // Wait for refreshBoard()'s tab read to finish so boardRequest clears before the next tick.
    await waitForBoardTick();
    assert.equal(await cards.count(), 2);

    // The next read keeps the current draw and focused disclosure until data arrives.
    const settleStatus = async () => {
      if (slowBoard) {
        await boardEntered;
        assert.equal(await status.getAttribute('aria-busy'), 'true');
        assert.equal((await status.textContent()).trim(), 'Updating…');
        const settled = waitForStatusSettled(page);
        releaseBoard();
        await settled;
      } else {
        await waitForStatusSettled(page);
      }
      await waitForBoardTick();
    };
    let release;
    hold = new Promise(resolve => { release = resolve; });
    try {
      armBoardHold();
      await page.clock.fastForward(30000);
      await status.locator('.sg.g-working').waitFor({ state: 'attached' });
      assert.equal(await status.getAttribute('aria-busy'), 'true');
      assert.equal(await cards.count(), 2, 'refresh keeps the last draw while the read is outstanding');
    } finally {
      release();
      hold = null;
    }

    const failed = page.locator('[data-prev-failed]');
    await failed.waitFor();
    const failedText = await failed.textContent();
    const expectedAstral = ('😀'.repeat(25) + 'a'.repeat(135) + '.json');
    const clippedAstral = [...expectedAstral].slice(0, 160).join('');
    assert.equal(clippedAstral.length, 185);
    assert.match(failedText, /5 unreadable records skipped/);
    assert.ok(failedText.includes('bad<&".json (malformed)'), failedText);
    assert.ok(failedText.includes('huge.json (oversized)'), failedText);
    assert.ok(failedText.includes('linked.json (symlink)'), failedText);
    assert.ok(failedText.includes(clippedAstral + ' (malformed)'), failedText);
    assert.ok(failedText.includes('bad\ufffdname.json (malformed)'), failedText);

    assert.equal(await cards.count(), 2);
    assert.equal(await summary.evaluate(el => document.activeElement === el), true);
    const staleText = await healthDetail.innerText();
    assert.match(staleText, /health stale/);
    assert.match(staleText, /Local unit\s+stale/);
    assert.match(staleText, /Edge route\s+stale/);
    assert.equal(staleText.includes('healthy'), false, 'stale observation must not show healthy');
    const expiredCard = cards.filter({ hasText: 'old-expired' });
    await expiredCard.waitFor();
    assert.match(await expiredCard.textContent(), /expired, awaiting cleanup/);
    assert.equal(await expiredCard.locator('[role="progressbar"]').count(), 0);
    assert.equal(await expiredCard.getByRole('link', { name: /^Open preview/ }).count(), 0);
    await settleStatus();
    assert.match(await status.textContent(), /Previews · 1 running/);

    armBoardHold();
    await page.clock.fastForward(30000);
    await page.getByText('No previews running. Ask an agent to start one.', { exact: true }).waitFor();
    assert.equal(await cards.count(), 0);
    await settleStatus();
    assert.match(await status.textContent(), /Previews · 0 running/);

    armBoardHold();
    await page.clock.fastForward(30000);
    const unavailable = page.locator('[data-prev-unavailable]');
    await unavailable.waitFor();
    assert.match(await unavailable.textContent(), /not collected/);
    assert.equal(await cards.count(), 0);
    await settleStatus();
    assert.match(await status.textContent(), /Previews · not collected/);
    assert.equal(apiHits, 4);
    if (slowBoard) assert.equal(slowBoardHits, 4);
    assert.deepEqual(diagnostics.failedAssets, [`GET ${origin}/api/previews (net::ERR_FAILED)`]);
    assert.deepEqual(diagnostics.consoleErrors, ['Failed to load resource: net::ERR_FAILED']);
    assert.deepEqual(diagnostics.pageErrors, []);
    assert.deepEqual(diagnostics.originViolations, []);
  } finally {
    closed = true;
    releaseBoard();
    await context.close();
  }
  if (slowBoard) return;

  // On compact screens the page itself keeps the unavailable message visible.
  const compactUnavailable = await open(390, 844, list);
  try {
    const checkCompact = await compactUnavailable.page.evaluate(() => {
      const root = document.querySelector('[data-page-root]');
      const bar = root.querySelector('[data-topbar]');
      const barRect = bar.getBoundingClientRect();
      return {
        barOverflow: bar.scrollWidth > bar.clientWidth + 1,
        pageOverflow: root.scrollWidth > root.clientWidth + 1,
        barHeight: barRect.height,
      };
    });
    assert.deepEqual(checkCompact, {
      barOverflow: false,
      pageOverflow: false,
      barHeight: 40,
    });
    assert.equal(await compactUnavailable.page.getByText('not collected', { exact: true }).last().isVisible(), true);
    assert.deepEqual(compactUnavailable.diagnostics.all(), []);
  } finally {
    await compactUnavailable.context.close();
  }
  const unavailableControl = await open(750, 665, list, false, true);
  try {
    assert.equal(await unavailableControl.page.getByRole('button', { name: 'Stop agents' }).isDisabled(), true);
    assert.equal(await unavailableControl.page.getByRole('button', { name: 'Resume agents' }).count(), 0);
  } finally {
    await unavailableControl.context.close();
  }
}

async function boundary() {
  for (const [width, height] of [[390, 844], [411, 793], [750, 665], [1440, 900]]) {
    const { context, page, diagnostics, touch } = await open(width, height, boundaryDetail);
    try {
      const selectedCard = page.locator('.prev-card.is-sel');
      await selectedCard.waitFor();
      const drawer = page.locator('[data-prev-drawer]');
      await drawer.waitFor();
      const cardText = await selectedCard.textContent();
      const drawerText = await drawer.textContent();
      assert.equal(await selectedCard.locator('[data-prev-detail]').getAttribute('href'), boundaryDetail);
      assert.ok(cardText.includes(maxHost), 'card includes 63-char-label hostname');
      assert.ok(cardText.includes(maxProject), 'card includes 80-char project name');
      assert.ok(drawerText.includes(maxId), 'drawer includes max-length id');
      assert.ok(drawerText.includes(maxHost), 'drawer includes 63-char-label hostname');
      assert.ok(drawerText.includes(maxProject), 'drawer includes 80-char project name');
      await layout(page, touch, 2);
      await alignment(page, 'boundary-' + width + 'x' + height);
      assert.deepEqual(diagnostics.all(), []);
    } finally {
      await context.close();
    }
  }
}

async function firstPaint() {
  const context = await createGuardedContext(browser, origin, { viewport: { width: 411, height: 793 }, hasTouch: true });
  try {
    const page = await context.newPage();
    const diagnostics = attachPageDiagnostics(page);
    let release;
    let started;
    const requested = new Promise(resolve => { started = resolve; });
    const hold = new Promise(resolve => { release = resolve; });
    await context.route('**/om-previews.css', async route => {
      started();
      await hold;
      await route.fallback();
    });
    try {
      await page.goto(origin + detail + query, { waitUntil: 'commit' });
      await requested;
      const early = await page.evaluate(() => ({
        paint: performance.getEntriesByName('first-contentful-paint').length,
        ready: document.documentElement.dataset.ready,
        inline: document.querySelectorAll('head style').length,
      }));
      assert.deepEqual(early, { paint: 0, ready: undefined, inline: 0 });
    } finally {
      release();
    }
    await waitForPageReady(page);
    assert.equal(await page.locator('head link[rel="stylesheet"][href$="/om-previews.css"]').count(), 1);
    assert.equal(await page.locator('.prev-grid').evaluate(grid => getComputedStyle(grid).display), 'grid');
    assert.deepEqual(diagnostics.all(), []);
  } finally {
    await context.close();
  }
}

try {
  if (scenario === 'behavior') await behavior();
  else if (scenario === 'slow-refresh') await behavior({ slowBoard: true });
  else if (scenario === 'first-paint') await firstPaint();
  else if (scenario === 'boundary') await boundary();
  else if (scenario === 'selection') {
    for (const screen of ASSERTED_SCREENS) {
      const [width, height] = screen.split('x').map(Number);
      const { context, page, diagnostics } = await open(width, height, detail);
      try {
        await page.locator('.prev-card.is-sel').waitFor();
        await page.locator('[data-prev-drawer]').waitFor();
        assert.deepEqual(diagnostics.all(), [], screen);
      } finally {
        await context.close();
      }
    }
  }
  else if (scenario.startsWith('gap-')) await frameGap(scenario.slice(4));
  else {
    assert.ok(Object.hasOwn(viewports, scenario));
    for (const [width, height] of viewports[scenario]) {
      const { context, page, diagnostics, touch } = await open(width, height, detail);
      try {
        await layout(page, touch);
        await alignment(page, width + 'x' + height);
        assert.deepEqual(diagnostics.all(), []);
      } finally {
        await context.close();
      }
    }
  }
} finally {
  await browser.close();
}
