import assert from 'node:assert/strict';
import { compactTouchLayout } from './compact-layout.mjs';
import { execFileSync, spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { createServer } from 'node:http';
import { join } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import {
  FIXTURE_CLOCK, FIXTURE_VERSION, FIXTURES_DIR, REPO_ROOT, STATIC_DIR,
  assertReleaseSeriesColours, attachPageDiagnostics, chromiumExecutable, createGuardedContext,
  frozenClockScript, loadPlaywright, requireFixtureOptIn, waitForPageReady,
} from './harness.mjs';

const { html, prefix, csp, mainRoutes } = JSON.parse(execFileSync('python3', ['-I', '-c', `
import json, sys
sys.path.insert(0, ${JSON.stringify(join(REPO_ROOT, 'kit', 'lib'))})
from om_browser_ui import server, web
assets = server.Assets()
name = server.MAIN_ROUTES['/']
csp = dict(web.security_headers({'origin': ''}))['Content-Security-Policy']
print(json.dumps({
  'html': assets.page(name, 'fixture-csrf', 'owner@example.com').decode(),
  'prefix': assets.prefix,
  'csp': csp,
  'mainRoutes': sorted(set(server.MAIN_ROUTES) | set(server.RENOVATION_ROUTES)),
}))
`], { encoding: 'utf8' }));

const ALLOWED_DESTINATIONS = new Set(mainRoutes);
const fixture = JSON.parse(readFileSync(join(FIXTURES_DIR, 'fixtures.json'), 'utf8'));
const scenario = process.argv[2] || 'row';
const sample = fixture.dashboard.timeline[0];
const id = sample.repo + sample.id.match(/^#\d+/)[0];
const DAY = FIXTURE_CLOCK.iso.slice(0, 10);
const NOW_SEC = Math.floor(FIXTURE_CLOCK.epochMs / 1000);
const LONG_RECIPIENT = 'Director tab ' + 'r'.repeat(200 - 'Director tab '.length);

function runProducer(code) {
  const script = `import json, sys\nsys.path.insert(0, ${JSON.stringify(join(REPO_ROOT, 'kit', 'lib'))})\n` + code;
  return JSON.parse(execFileSync('python3', ['-I', '-c', script], { encoding: 'utf8' }));
}

function baseBoard() {
  return {
    work: [
      { id, repo: sample.repo, item: sample.id, stage: 'working', status: 'Working' },
      { id: 'os#745', repo: sample.repo, item: 'Waiting panel', stage: 'paused', status: 'Paused' },
      {
        id: 'os#755', repo: sample.repo, item: 'Diff markers', stage: 'next', status: 'Queued',
        report_blocker: 'Waits on ' + sample.id.match(/^#\d+/)[0],
      },
    ],
    agents: [
      { node: 'role:os/lead', role: 'lead', status: 'working' },
    ],
    releases: [],
    steps: [],
    build: [{
      stale: false,
      usage: {
        read_at: FIXTURE_CLOCK.iso,
        providers: [
          {
            provider: 'claude',
            used_percent: 41,
            resets_at: '2026-12-08T00:00:00+08:00',
            read_at: FIXTURE_CLOCK.iso,
            source: 'exact',
            stale: false,
          },
          {
            provider: 'antigravity',
            used_percent: null,
            dispatches_today: 4,
            read_at: FIXTURE_CLOCK.iso,
            source: 'pod-orca',
          },
        ],
        gaps: [],
      },
      digest: {
        last_sent_at: DAY + 'T09:00:00+08:00',
        next_at: DAY + 'T21:00:00+08:00',
      },
      timeline: {
        work: {
          [id]: {
            events: [],
            segments: [
              {
                state: 'working',
                source: 'report',
                start_at: DAY + 'T10:00:00+08:00',
                end_at: DAY + 'T15:00:00+08:00',
                started_before_day: false,
              },
            ],
            earlier_unavailable: false,
            binding_unavailable: false,
            omitted_events: 0,
          },
        },
      },
    }],
  };
}

let boardRead = baseBoard();
let boardSnapshot = 'fresh';
let answersEnvelope = { coverage: 'complete', omitted_answers: 0, answers: [] };
let boardHandler = null;
let answersHandler = null;
const apiRequests = [];
let stopControl = null;
let confirmStop = null;
const controlRequests = [];

function resetHandlers() {
  boardRead = baseBoard();
  boardSnapshot = 'fresh';
  answersEnvelope = { coverage: 'complete', omitted_answers: 0, answers: [] };
  boardHandler = null;
  answersHandler = null;
  stopControl = null;
  confirmStop = null;
  apiRequests.length = 0;
  controlRequests.length = 0;
}

function dashboardFixtureReads() {
  const dashboard = fixture.dashboard;
  const now = FIXTURE_CLOCK.epochMs;
  const { status: waitsStatus, items: drawnWaits } = dashboard.podWaits;
  const podWaits = drawnWaits.map(({ repository, objective, type, value, age }) => {
    // The deck stores display words. The owner-board API supplies a slug and timestamp.
    const [, issue] = objective.match(/^#(\d+)\b/);
    const [, hours = '0', minutes = '0'] = age.match(/^(?:(\d+)h(?: |$))?(?:(\d+)m)?$/);
    return { repository, objective: 'issue-' + issue, type, value,
      at: NOW_SEC - Number(hours) * 3600 - Number(minutes) * 60 };
  });
  const morning = Date.parse(DAY + 'T08:00:00+08:00');
  const fromPct = percent => new Date(morning + (now - morning) * percent / 100).toISOString();
  const work = [];
  const timeline = {};
  const stuckBySlug = new Map((fixture.stuck?.tasks || []).map(t => [t.slug, t]));
  for (const row of dashboard.timeline) {
    const num = row.id.match(/^#(\d+)/)[1];
    const key = row.repo + '#' + num;
    const stuckTask = stuckBySlug.get(num);
    const workRow = { id: key, repo: row.repo, stage: 'working', item: row.id, status: row.word, report_reason: row.note };
    if (row.word === 'failed' && stuckTask?.since) {
      workRow.report_blocker = `failed a test at ${stuckTask.since} · Coordinator is on it`;
    }
    work.push(workRow);
    timeline[key] = {
      events: [],
      segments: row.segs.map(([start, length, state]) => ({
        start_at: fromPct(start),
        end_at: fromPct(start + length),
        state,
        source: 'report',
        started_before_day: false,
        reason: row.note,
      })),
      earlier_unavailable: false,
      binding_unavailable: false,
      omitted_events: 0,
    };
  }
  for (const [source, stage, status] of [
    [dashboard.queueHolds.paused, 'paused', 'Paused'],
    [dashboard.queueHolds.queued, 'next', 'Queued'],
  ]) {
    for (const [i, row] of source.entries()) {
      work.push({
        id: stage + '-' + i, repo: 'os', item: row.work, stage, status,
        holder: row.holder, report_reason: row.why, report_short: row.since, changed_short: row.since,
      });
    }
  }
  const stageTotals = [
    ['backlog', 'Open', 83], ['next', 'Queued', 11], ['working', 'working', 29],
    ['working', 'in review', 3], ['working', 'delivered', 7], ['done', 'Closed', 143],
  ];
  for (const [stage, status, total] of stageTotals) {
    const loaded = work.filter(row => row.stage === stage && row.status === status).length;
    for (let i = loaded; i < total; i++) {
      work.push({ id: 'frame-' + status.replace(/ /g, '-') + '-' + i, stage, status, closed_at: FIXTURE_CLOCK.iso });
    }
  }
  const [card, step] = dashboard.waiting;
  const agents = [];
  const addAgent = node => {
    if (!node.job && node.role !== 'director') agents.push({ node: node.id, role: node.role, status: node.st });
    for (const child of node.kids || []) addAgent(child);
  };
  for (const group of Object.values(fixture.agents['17'])) {
    for (const node of Array.isArray(group) ? group : [group]) if (node) addAgent(node);
  }
  const releaseRows = [
    { id: 'pod:2.4.1', product: 'Pod', version: '2.4.1', dev: 'now', edge: 'n/a', summary: 'Installed tool readback', issues: [] },
    { id: 'orca:1.10.2', product: 'Orca', version: '1.10.2', dev: 'now', edge: 'n/a', summary: 'Installed tool readback', issues: [] },
    ...dashboard.releases.map((row, idx) => {
      const earlier = row.when.startsWith('Tue ');
      const date = earlier ? DAY.slice(0, 8) + '01' : DAY;
      return {
        id: 'omctl:' + row.v,
        product: 'OS',
        version: row.v,
        summary: row.iss,
        date,
        publication: idx < 2 ? 'prepared' : 'published',
        at: date + 'T' + row.when.slice(-5) + ':00+08:00',
      };
    }),
  ];
  const todayStart = Date.parse(DAY + 'T00:00:00+08:00');
  const fmtDay = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit' });
  const shipped14d = dashboard.shipped14.map((entry, idx) => {
    const dayMs = todayStart - (dashboard.shipped14.length - 1 - idx) * 86_400_000 + 12 * 3600_000;
    return { date: fmtDay.format(new Date(dayMs)), dev: entry[2], train: entry[2] === null ? null : idx === dashboard.shipped14.length - 1 ? 2 : 0,
      edge: idx === dashboard.shipped14.length - 1 ? 1 : null };
  });
  const summary = {
    work,
    releases: [],
    agents,
    steps: [{
      id: 'example-step-11',
      title: step.title,
      from: 'Director',
      status: 'open',
      blocker: '',
      parts: fixture.steps.step750.map(p => (
        p.kind === 'command' ? { kind: 'command', where: p.where || 'dev terminal', text: p.code || p.text || 'omctl help' }
          : p.kind === 'prompt' ? { kind: 'prompt', to: p.to || 'Director tab', text: p.text || 'Continue' }
            : { kind: 'instruction', text: p.text || 'Follow the step.' }
      )),
      created: DAY + 'T' + step.time + ':00+08:00',
    }],
    build: [{
      stale: false,
      timeline: { work: timeline },
      pod_waits: { status: waitsStatus, items: podWaits },
      usage: {
        read_at: FIXTURE_CLOCK.iso,
        providers: [{
          provider: 'claude',
          used_percent: 41,
          resets_at: '2026-12-08T00:00:00+08:00',
          read_at: FIXTURE_CLOCK.iso,
          source: 'exact',
          stale: false,
        }],
        gaps: [],
      },
      digest: {
        last_sent_at: DAY + 'T09:00:00+08:00',
        next_at: DAY + 'T21:00:00+08:00',
      },
      release_history: {
        train_version: '5.0.145',
        current: {
          dev: { state: 'verified', version: '5.0.145' },
          edge: { state: 'verified', version: '5.0.143' },
        },
      },
      needs_you: {
        coverage: 'complete',
        omitted_cards: 0,
        posts: fixture.needsYou.posts,
        cards: [{
          kind: 'question',
          title: card.title,
          from: '△ Analyst',
          expires_at: Date.parse(DAY + 'T22:00:00+08:00') / 1000,
          opened_at: Date.parse(DAY + 'T' + card.time + ':00+08:00') / 1000,
        }],
        telegram_url: 'https://t.me/CeFixtureBot',
      },
      telegram_until: Date.parse(DAY + 'T22:00:00+08:00') / 1000,
      sleeping_work: {
        total: dashboard.sleeping.length,
        complete: true,
        rows: dashboard.sleeping.map(row => ({
          repo: row.repo,
          worktree: row.branch,
          branch: row.branch,
          ahead: row.add,
          behind: row.del,
          verdict: row.merged ? 'merged' : 'to_land',
          age: row.age,
        })),
      },
      release_rows: releaseRows,
      release_rows_omitted: 0,
      shipped_14d: shipped14d,
      since: fixture.since,
      stage_medians_7d: fixture.stuck.stageMedians7d,
      kpi_sparks: {
        needs_you: [0.2, 0.4, 0.3, 0.6, 0.5, 0.7, 0.8],
        moving: [0.4, 0.6, 0.5, 0.7, 0.85, 0.8, 0.9],
        needs_look: [0.2, 0.1, 0.4, 0.3, 0.2, 0.3, 0.4],
      },
      system_count: 1,
      previews_count: 0,
    }],
  };
  const answers = dashboard.recentAnswers.map((row, idx) => ({
    title: row.q,
    answer: row.a,
    answered_at: Math.floor(Date.parse(DAY + 'T' + row.time + ':00+08:00') / 1000) - idx,
    state: 'delivered',
    delivery_status: 'delivered',
    overdue: false,
  }));
  return { summary, answers, omittedAnswers: 319 };
}

const files = new Map([
  ['om-font.css', 'text/css'], ['om-ui.css', 'text/css'], ['om-dashboard.css', 'text/css'],
  ['om-ui.js', 'text/javascript'], ['om-site.js', 'text/javascript'], ['om-work-read.js', 'text/javascript'], ['om-work-pages.js', 'text/javascript'], ['om-dashboard.js', 'text/javascript'],
  ['fonts/SourceCodeVF-Upright.ttf.woff2', 'font/woff2'],
]);

const send = (response, status, type, body, headers = {}) => {
  response.writeHead(status, { 'Content-Type': type, 'Cache-Control': 'no-store', Connection: 'close', ...headers });
  response.end(body);
};

// The synthetic landing document needs to opt in before Chromium activates the navigation.
const landingTransition = '@view-transition { navigation: auto; }';
const landingStyleHash = createHash('sha256').update(landingTransition).digest('base64');
const landingCsp = csp.replace("style-src 'self'", `style-src 'self' 'sha256-${landingStyleHash}'`);

const server = createServer(async (request, response) => {
  const url = new URL(request.url, 'http://127.0.0.1');
  const controlReply = () => send(response, 200, 'application/json', JSON.stringify({ ok: true, stop_control: stopControl }));
  if (url.pathname === '/api/status' && request.method === 'GET') return controlReply();
  if (url.pathname === '/api/control/stop' || url.pathname === '/api/control/resume') {
    if (request.method !== 'POST' || request.headers['x-om-csrf'] !== 'fixture-csrf') {
      return send(response, 403, 'text/plain', 'Forbidden');
    }
    const stopped = url.pathname.endsWith('/stop');
    controlRequests.push(url.pathname);
    if (stopped && confirmStop) await confirmStop;
    stopControl = { available: true, stopped };
    return controlReply();
  }
  if (request.method !== 'GET') return send(response, 405, 'text/plain', 'GET required');
  if (url.pathname === '/') {
    const gate = requireFixtureOptIn(request.url);
    if (!gate.allowed) return send(response, gate.status, 'text/plain', gate.error);
    return send(response, 200, 'text/html', html, { 'Content-Security-Policy': csp });
  }
  if (url.pathname === '/dashboard/cells') {
    const gate = requireFixtureOptIn(request.url);
    if (!gate.allowed) return send(response, gate.status, 'text/plain', gate.error);
    return send(response, 200, 'text/html; charset=utf-8', buildAlignmentSpecimen());
  }
  if (ALLOWED_DESTINATIONS.has(url.pathname) && url.pathname !== '/') {
    return send(response, 200, 'text/html', `<!doctype html><head><style>${landingTransition}</style><link rel="stylesheet" href="${prefix}app/om-ui.css"><title>${url.pathname}</title></head><body><main data-route-landing="${url.pathname}">${url.pathname}</main></body>`, { 'Content-Security-Policy': landingCsp });
  }
  if (url.pathname === '/api/om') {
    if (request.headers['x-om-csrf'] !== 'fixture-csrf') return send(response, 403, 'text/plain', 'Forbidden');
    apiRequests.push(url.pathname + url.search);
    const view = url.searchParams.get('view');
    if (view === 'board' || view === 'now') {
      const reply = (status = 200, body = { ok: true, snapshot: boardSnapshot, board: boardRead }) => {
        send(response, status, 'application/json', JSON.stringify(body));
      };
      if (view === 'board' && boardHandler) return boardHandler(url, reply, response);
      return reply();
    }
    if (view === 'answers') {
      const reply = (status = 200, body = {
        ok: status === 200,
        snapshot: boardSnapshot,
        state: answersEnvelope.coverage,
        answers: answersEnvelope,
      }) => {
        send(response, status, 'application/json', JSON.stringify(body), {
          'Cache-Control': 'private, no-store',
          Pragma: 'no-cache',
        });
      };
      if (answersHandler) return answersHandler(url, reply, response);
      return reply();
    }
  }
  const app = prefix + 'app/';
  const file = url.pathname.startsWith(app) ? url.pathname.slice(app.length) : '';
  if (files.has(file)) return send(response, 200, files.get(file), readFileSync(join(STATIC_DIR, file)));
  return send(response, 404, 'text/plain', 'Not found');
});

await new Promise((resolve, reject) => {
  server.once('error', reject);
  server.listen(0, '127.0.0.1', resolve);
});
const origin = 'http://127.0.0.1:' + server.address().port;
const pageUrl = origin + '/?fixture=' + FIXTURE_VERSION;
const desk = [[3440, 1440], [2560, 1440], [1920, 1080], [1440, 900], [1024, 768]];
const touch = [[768, 1024], [750, 665], [411, 793], [390, 844]];
const allScreens = [...desk, ...touch];

async function openPage(browser, [width, height], hasTouch) {
  const violations = [];
  const context = await createGuardedContext(browser, origin, { viewport: { width, height }, hasTouch, isMobile: hasTouch },
    { onViolation: violation => violations.push(violation) });
  await context.addInitScript(frozenClockScript());
  const page = await context.newPage();
  page.setDefaultTimeout(5000);
  return { page, context, diagnostics: attachPageDiagnostics(page, { originViolations: violations }) };
}

async function assertDashboard(page, location) {
  const response = await page.goto(location);
  assert.equal(response.status(), 200);
  await waitForPageReady(page);
  assert.equal(await page.locator('[data-page-root] main[aria-label="Dashboard"]').count(), 1);
  assert.equal(await page.locator('.utb').count(), 1);
}

async function checkSettledOperation(browser) {
  resetHandlers();
  const operationId = 'op-0123456789ab';
  const proofId = 'op-abcdef012345';
  const issueId = 'os#5';
  const issueUrl = 'https://github.com/j3w1/os/issues/5';
  const closedAt = DAY + 'T10:00:00+08:00';
  const work = [
    { id: operationId, item: `${operationId} · dev.roles.resume · settled as superseded by ${proofId}`,
      kind: 'operation', repo: 'OS', stage: 'done', status: 'Done', closed_at: closedAt },
    { id: issueId, item: 'Closed issue fixture', kind: 'issue', repo: 'os', stage: 'done',
      status: 'Done', closed_at: closedAt, url: issueUrl },
  ];
  const timeline = runProducer(`
from om_work import board

closed_at = ${JSON.stringify(closedAt)}
operation = {'state': 'failed', 'history': [
    {'state': 'running', 'at': ${JSON.stringify(DAY + 'T09:00:00+08:00')}},
    {'state': 'failed', 'at': closed_at},
]}
history = {'work': {
    ${JSON.stringify(operationId)}: board._timeline_entry(
        board._operation_events(operation, settlement=board._seconds(closed_at))),
    ${JSON.stringify(issueId)}: board._timeline_entry(
        [board._event('github', 'closed', closed_at)]),
}}
rows = [{'id': ident, 'lane': 'done'} for ident in [${JSON.stringify(operationId)}, ${JSON.stringify(issueId)}]]
print(json.dumps(board._view_timeline(history, rows, stale=False, observed=${NOW_SEC})))
`);
  const board = baseBoard();
  boardRead = { ...board, work, build: [{ ...board.build[0], timeline }] };

  for (const [screen, touchInput] of [[[411, 793], true], [[1366, 850], false]]) {
    const { page, context, diagnostics } = await openPage(browser, screen, touchInput);
    try {
      await assertDashboard(page, pageUrl + '#row=' + encodeURIComponent(operationId));
      const timelinePanel = page.locator('[data-timeline-panel]');
      assert.equal(await timelinePanel.locator('.tl-row').count(), 2);
      const settled = timelinePanel.locator(`[data-dashboard-row="${operationId}"]`);
      assert.equal(await settled.getAttribute('href'), null);
      assert.equal(await settled.getAttribute('aria-current'), 'true');
      assert.equal(await settled.evaluate(node => document.activeElement === node), true);
      assert.equal(await settled.locator('.tl-name').textContent(), work[0].item);
      assert.equal(await settled.locator('.tl-pt[data-point-kind="settled"].k-failed').count(), 1);
      assert.equal(await settled.locator('.tl-dur').textContent(), '');
      const issue = timelinePanel.locator(`[data-dashboard-row="${issueId}"]`);
      assert.equal(await issue.getAttribute('href'), issueUrl);
      assert.equal(await issue.locator('.tl-pt[data-point-kind="settled"].k-delivered').count(), 1);
      const closed = page.locator('.f-stage').filter({ hasText: 'closed 7d' });
      assert.equal(await closed.locator('.fn').textContent(), '2');
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
      assert.deepEqual(diagnostics.all(), []);
    } finally {
      await context.close();
    }
  }
}

// ---- Scenario 1: row links (initial, queue auto-reveal, dynamic hashchange, missing ID, a11.2 queue dependency filtering & deferred reveal) ----
async function checkRowLinks(browser) {
  resetHandlers();
  // Add backlog & closed non-rendered targets alongside selectable timeline row for queue dependency checks (a11.2)
  const rowLinkBoard = () => ({
    ...baseBoard(),
    work: [
      ...baseBoard().work,
      { id: 'os#910', repo: sample.repo, item: 'Backlog target', stage: 'backlog', status: 'Open' },
      { id: 'os#911', repo: sample.repo, item: 'Closed target', stage: 'done', status: 'Closed' },
      {
        id: 'os#756', repo: sample.repo, item: 'Queued on backlog', stage: 'next', status: 'Queued',
        report_blocker: 'Waits on #910',
      },
      {
        id: 'os#757', repo: sample.repo, item: 'Paused on closed', stage: 'paused', status: 'Paused',
        report_blocker: 'Waits on #911',
      },
    ],
  });
  boardRead = rowLinkBoard();
  const { page, context, diagnostics } = await openPage(browser, [1440, 900], false);
  try {
    // Initial timeline row link selects, reveals and focuses (preserving #row= format, no X5 flash animation)
    await assertDashboard(page, pageUrl + '#row=' + encodeURIComponent(id));
    assert.equal(await page.locator('[data-timeline-panel] .tl-row').count(), 1);
    let selected = page.locator('[data-dashboard-row][aria-current="true"]');
    assert.equal(await selected.count(), 1);
    assert.equal(await selected.getAttribute('data-dashboard-row'), id);
    assert.equal(await selected.evaluate(node => document.activeElement === node), true);
    assert.equal(await selected.evaluate(node => getComputedStyle(node).animationName), 'none');

    // Changing hash dynamically to a Queue & holds row auto-opens panel, updates selection & focuses it
    await page.evaluate(target => { window.location.hash = '#row=' + encodeURIComponent(target); }, 'os#745');
    await page.waitForFunction(() => document.querySelector('[data-dashboard-row][aria-current="true"]')?.dataset.dashboardRow === 'os#745');
    assert.equal(await page.locator('[data-queue-holds]').isVisible(), true);
    selected = page.locator('[data-dashboard-row][aria-current="true"]');
    assert.equal(await selected.count(), 1);
    assert.equal(await selected.evaluate(node => document.activeElement === node), true);

    // Queue dependency links: selectable timeline target gets /#row= link; backlog & closed targets get plain text with no /#row= link
    const qhPanel = page.locator('[data-queue-holds]');
    const depLive = qhPanel.locator('[data-dashboard-row="os#755"] .qh-y');
    assert.equal(await depLive.locator('a').getAttribute('href'), '/#row=' + encodeURIComponent(id));
    const depBacklog = qhPanel.locator('[data-dashboard-row="os#756"] .qh-y');
    assert.match(await depBacklog.textContent(), /#910/);
    assert.equal(await depBacklog.locator('a').count(), 0, 'Backlog dependency must not emit /#row= link');
    const depClosed = qhPanel.locator('[data-dashboard-row="os#757"] .qh-y');
    assert.match(await depClosed.textContent(), /#911/);
    assert.equal(await depClosed.locator('a').count(), 0, 'Closed non-rendered dependency must not emit /#row= link');

    // Clicking the selectable queue dependency link selects and focuses the destination row
    await depLive.locator('a').click();
    await page.waitForFunction(target => document.querySelector('[data-dashboard-row][aria-current="true"]')?.dataset.dashboardRow === target, id);
    assert.equal(await page.locator(`[data-dashboard-row="${id}"]`).evaluate(node => document.activeElement === node), true);

    // Changing hash to a missing ID silently keeps normal Dashboard with 0 selected rows
    await page.evaluate(() => { window.location.hash = '#row=fixture%23999999'; });
    await page.waitForFunction(() => document.querySelectorAll('[data-dashboard-row][aria-current="true"]').length === 0);
    assert.equal(await page.locator('[data-timeline-panel] .tl-row').count(), 1);

    // Fresh load with missing ID keeps normal Dashboard silently
    await assertDashboard(page, pageUrl + '&load=0#row=' + encodeURIComponent('fixture#999999'));
    assert.equal(await page.locator('[data-timeline-panel] .tl-row').count(), 1);
    assert.equal(await page.locator('[data-dashboard-row][aria-current="true"]').count(), 0);
    assert.deepEqual(diagnostics.all(), []);
  } finally {
    await context.close();
  }

  // Deferred reveal across failed initial draw (503) -> must reveal and focus EXACTLY ONCE when eventually drawn
  resetHandlers();
  boardRead = rowLinkBoard();
  let failFirst = true;
  boardHandler = (_url, reply) => {
    if (failFirst) {
      failFirst = false;
      return reply(503, { ok: false, error: 'unavailable' });
    }
    return reply(200, { ok: true, snapshot: 'fresh', board: boardRead });
  };
  {
    const { page, context, diagnostics } = await openPage(browser, [1440, 900], false);
    try {
      await page.clock.install({ time: new Date(FIXTURE_CLOCK.iso) });
      await assertDashboard(page, pageUrl + '&load=deferred#row=' + encodeURIComponent('os#745'));
      assert.equal(await page.locator('[data-wait-unavailable="1"]').count(), 1);
      assert.equal(await page.locator('[data-dashboard-row][aria-current="true"]').count(), 0);

      // Next refresh succeeds: deferred reveal must NOT have been consumed by the failed initial draw.
      // Wait for both board and answers fetches to settle (/updated/) so a trailing answers redraw
      // cannot replace the row DOM node between locator resolution and activeElement evaluation.
      await page.clock.fastForward(30000);
      await page.waitForFunction(() => document.querySelector('[data-dashboard-row][aria-current="true"]')?.dataset.dashboardRow === 'os#745'
        && /updated/.test(document.querySelector('.utb-status')?.textContent ?? ''));
      assert.equal(await page.locator('[data-queue-holds]').isVisible(), true);
      assert.equal(await page.locator('[data-dashboard-row="os#745"]').evaluate(n => document.activeElement === n), true, 'Deferred reveal must focus target once drawn');

      // Move focus to another control and trigger another refresh -> reveal must NOT repeat or steal focus
      const agentsTab = page.locator('.sub-tabs a[href="/agents"]');
      await agentsTab.focus();
      await page.clock.fastForward(30000);
      await page.waitForFunction(() => /updated/.test(document.querySelector('.utb-status')?.textContent ?? ''));
      assert.equal(await page.locator('[data-dashboard-row="os#745"]').getAttribute('aria-current'), 'true');
      assert.equal(await page.locator('.sub-tabs a[href="/agents"]').evaluate(n => document.activeElement === n), true, 'Deferred reveal must happen exactly once');
      const unexpected = diagnostics.all().filter(d => !/503|Service Unavailable/.test(d));
      assert.deepEqual(unexpected, []);
    } finally {
      await context.close();
    }
  }

  // Waiting-card <article> focus preservation across concurrent answers redraw and periodic refresh (#22)
  resetHandlers();
  const baseWaitingBoard = baseBoard();
  boardRead = {
    ...baseWaitingBoard,
    work: [
      ...baseWaitingBoard.work,
      { id: 'os#758', repo: sample.repo, item: 'Waiting card item', stage: 'you', status: 'Waiting on you' },
      { id: 'os#759', repo: sample.repo, item: 'Waiting work item', stage: 'you', status: 'Waiting on you', next: 'Approve rollout' },
    ],
    steps: [{
      id: 'wait-focus-step',
      title: 'Confirm waiting step',
      from: 'Director',
      status: 'open',
      blocker: '',
      created: FIXTURE_CLOCK.iso,
      parts: [{ kind: 'instruction', text: 'Check waiting step focus.' }],
    }],
    build: [{
      ...baseWaitingBoard.build[0],
      needs_you: {
        coverage: 'complete',
        omitted_cards: 0,
        posts: [],
        cards: [{
          kind: 'question',
          title: 'Approve waiting card?',
          from: 'Analyst',
          opened_at: NOW_SEC - 120,
          expires_at: NOW_SEC + 3600,
          work_id: 'os#758',
        }],
        telegram_url: 'https://t.me/CeFixtureBot',
      },
      telegram_until: NOW_SEC + 3600,
    }],
  };
  {
    const { page, context, diagnostics } = await openPage(browser, [1440, 900], false);
    try {
      await page.clock.install({ time: new Date(FIXTURE_CLOCK.iso) });
      // Hold answers on initial load so board draws & reveals #row=os#758 first, then answers triggers a trailing redraw
      let releaseAnswers;
      const holdAnswers = new Promise(resolve => { releaseAnswers = resolve; });
      answersHandler = (_url, reply) => { holdAnswers.then(() => reply()); };
      await page.goto(pageUrl + '&load=wait-focus#row=' + encodeURIComponent('os#758'), { waitUntil: 'load' });
      await page.waitForFunction(() => document.querySelector('[data-wait-kind="card"][data-dashboard-row="os#758"][aria-current="true"]') !== null);
      const cardRow = page.locator('[data-wait-kind="card"][data-dashboard-row="os#758"]');
      assert.ok(await cardRow.getAttribute('data-focus-id'), 'card waiting article must carry data-focus-id');
      assert.equal(await cardRow.evaluate(n => document.activeElement === n), true, 'initial #row= reveal must focus card waiting article');

      // Release concurrent answers fetch -> trailing redraw must replace DOM and preserve keyboard focus on the card <article>
      const beforeAnswers = await cardRow.evaluateHandle(n => n);
      answersHandler = null;
      releaseAnswers();
      await page.waitForFunction(
        prev => !prev.isConnected && /updated/.test(document.querySelector('.utb-status')?.textContent ?? ''),
        beforeAnswers,
      );
      await beforeAnswers.dispose();
      assert.equal(await cardRow.evaluate(n => document.activeElement === n), true, 'card waiting article must keep focus across concurrent answers redraw');

      // Periodic refresh must preserve focus on card, step, and work waiting <article> elements
      for (const [kind, targetId] of [
        ['card', 'os#758'],
        ['step', 'owner:wait-focus-step'],
        ['work', 'os#759'],
      ]) {
        const article = page.locator(`[data-wait-kind="${kind}"][data-dashboard-row="${targetId}"]`);
        assert.equal(await article.count(), 1, `expected ${kind} waiting article ${targetId}`);
        const focusId = await article.getAttribute('data-focus-id');
        assert.ok(focusId && focusId.startsWith(`${kind}:`), `${kind} waiting article must carry ${kind}: data-focus-id`);
        await article.focus();
        assert.equal(await article.evaluate(n => document.activeElement === n), true);
        const beforeRefresh = await article.evaluateHandle(n => n);
        await page.clock.fastForward(30000);
        await page.waitForFunction(
          prev => !prev.isConnected && /updated/.test(document.querySelector('.utb-status')?.textContent ?? ''),
          beforeRefresh,
        );
        await beforeRefresh.dispose();
        assert.equal(
          await page.locator(`[data-wait-kind="${kind}"][data-dashboard-row="${targetId}"]`).evaluate(n => document.activeElement === n),
          true,
          `${kind} waiting article must keep keyboard focus across periodic refresh`,
        );
      }

      // If a focused waiting card disappears on refresh, focus falls back to wait-scroll instead of document.body
      const workArticle = page.locator('[data-wait-kind="work"][data-dashboard-row="os#759"]');
      await workArticle.focus();
      boardRead = {
        ...boardRead,
        work: boardRead.work.filter(r => r.id !== 'os#759'),
      };
      await page.clock.fastForward(30000);
      await page.waitForFunction(() => document.querySelector('[data-wait-kind="work"][data-dashboard-row="os#759"]') === null
        && /updated/.test(document.querySelector('.utb-status')?.textContent ?? ''));
      assert.equal(
        await page.evaluate(() => document.activeElement?.getAttribute('data-focus-id')),
        'wait-scroll',
        'removing a focused waiting article must fall back to wait-scroll',
      );

      // Removing the final focused waiting card must also fall back to the empty wait-scroll target instead of document.body
      const stepArticle = page.locator('[data-wait-kind="step"][data-dashboard-row="owner:wait-focus-step"]');
      await stepArticle.focus();
      assert.equal(await stepArticle.evaluate(n => document.activeElement === n), true);
      boardRead = {
        ...boardRead,
        work: boardRead.work.filter(r => r.id !== 'os#758'),
        steps: [],
        build: [{
          ...boardRead.build[0],
          needs_you: {
            ...boardRead.build[0].needs_you,
            cards: [],
          },
        }],
      };
      await page.clock.fastForward(30000);
      await page.waitForFunction(() => document.querySelectorAll('[data-wait-panel] .wait-card').length === 0
        && document.querySelector('[data-wait-panel] [data-wait-empty]') !== null
        && /updated/.test(document.querySelector('.utb-status')?.textContent ?? ''));
      assert.equal(
        await page.locator('[data-wait-panel] [data-wait-empty][data-focus-id="wait-scroll"]').evaluate(n => document.activeElement === n),
        true,
        'removing the final focused waiting article must fall back to empty wait-scroll target',
      );
      assert.deepEqual(diagnostics.all(), []);
    } finally {
      await context.close();
    }
  }
}

// ---- Scenario 2: C30 queue & holds + D49 single-bucket + Unknown != queued ----
async function checkQueue(browser, screens, hasTouch) {
  resetHandlers();
  boardRead = {
    ...baseBoard(),
    work: [
      { id, repo: sample.repo, item: sample.id, stage: 'working', status: 'Working' },
      { id: 'os#745', repo: sample.repo, item: 'Waiting panel', stage: 'paused', status: 'Paused' },
      {
        id: 'os#746', repo: sample.repo, item: 'Held blocked item', stage: 'working', status: 'Blocked',
        pod_hold: true, report_blocker: 'Held by coordinator',
      },
      {
        id: 'os#755', repo: sample.repo, item: 'Diff markers', stage: 'next', status: 'Queued',
        report_blocker: 'Waits on ' + sample.id.match(/^#\d+/)[0],
      },
      { id: 'os#756', repo: sample.repo, item: 'Unobserved row', stage: 'next', status: 'Unknown' },
    ],
  };
  const { page, context, diagnostics } = await openPage(browser, screens[0], hasTouch);
  try {
    await assertDashboard(page, pageUrl);
    logPhase(`queue loaded ${screens[0].join('x')}`);
    for (let i = 0; i < screens.length; i++) {
      const [width, height] = screens[i];
      if (i > 0) {
        await page.setViewportSize({ width, height });
        await page.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))));
      }
      const [queued, paused] = await page.locator('[data-qh-toggle]').all();
      assert.equal(await page.locator('[data-qh-toggle]').count(), 2);
      // Unknown row in next is NOT queued (queued = 1); pod_hold blocked row is in paused ONLY (paused = 2, blocked = 0)
      assert.equal(Number(await queued.locator('.fn').textContent()), 1);
      assert.equal(Number(await paused.locator('.ln').textContent()), 2);
      const blockedText = await page.locator('.look-grid .look-cell').first().locator('.ln').textContent();
      assert.equal(Number(blockedText), 0, 'Proved pod_hold must not repeat in blocked (D49)');

      const panel = page.locator('[data-queue-holds]');
      assert.equal(await panel.isVisible(), false);
      for (const control of [queued, paused]) {
        assert.equal(await control.getAttribute('aria-controls'), 'queue-holds');
      }
      if (hasTouch) {
        const compact = await compactTouchLayout(page, { root: '[data-page-root]', controls: '[data-qh-toggle]' });
        assert.equal(compact.n.controls, 2);
        assert.deepEqual(compact.faults, []);
      }
      await paused.click();
      assert.equal(await panel.isVisible(), true);
      assert.match(await panel.evaluate(node => node.previousElementSibling.querySelector('h2').textContent), /^Flow\b/);
      assert.deepEqual(await page.locator('[data-qh-toggle]').evaluateAll(nodes =>
        nodes.map(node => node.getAttribute('aria-expanded'))), ['true', 'true']);
      const groupCounts = await panel.locator('.qh-grp').evaluateAll(groups => groups.map(group => {
        let count = 0;
        for (let row = group.nextElementSibling; row?.matches('.qh-row'); row = row.nextElementSibling) count++;
        return [group.querySelector('b').textContent, count];
      }));
      assert.deepEqual(groupCounts, [
        ['Paused', Number(await paused.locator('.ln').textContent())],
        ['Queued', Number(await queued.locator('.fn').textContent())],
      ]);
      assert.equal(await panel.locator('.qh-y a').getAttribute('href'), '/#row=' + encodeURIComponent(id));
      await queued.click();
      assert.equal(await panel.isVisible(), false);
      assert.deepEqual(await page.locator('[data-qh-toggle]').evaluateAll(nodes =>
        nodes.map(node => node.getAttribute('aria-expanded'))), ['false', 'false']);
      assert.deepEqual(diagnostics.all(), []);
      logPhase(`queue checked ${width}x${height}`);
    }
  } finally {
    await context.close();
  }
}

// ---- Scenario 3: Layout, I8, I11, served face, real route table, Fold switcher & resize, 200-char prompt hit-test, typed word ----
async function checkPageContracts(browser, screens, hasTouch) {
  resetHandlers();
  boardRead = {
    ...baseBoard(),
    agents: [
      { node: 'fixture-working', role: 'worker', status: 'working' },
      { node: 'director', role: 'director', status: 'working' },
      { node: 'fixture-review', role: 'reviewer', status: 'working' },
    ],
    steps: [{
      id: 'control-proof', title: 'Check the fixture result', status: 'open', created: FIXTURE_CLOCK.iso, blocker: '',
      parts: [
        { kind: 'instruction', text: 'Read the result.' },
        { kind: 'command', where: 'dev terminal', text: 'omctl help' },
        { kind: 'command', where: 'dev terminal', text: 'DRAINED' },
        { kind: 'prompt', to: LONG_RECIPIENT, text: 'Check the result.' },
      ],
    }],
  };
  const font = JSON.parse(readFileSync(join(FIXTURES_DIR, 'index.json'), 'utf8')).font.used;
  stopControl = { available: true, stopped: false };
  for (const screen of screens) {
    const { page, context, diagnostics } = await openPage(browser, screen, hasTouch);
    try {
      await assertDashboard(page, pageUrl);
      // Single bar owner: zero /api/om?view=now requests
      assert.equal(apiRequests.filter(r => r.includes('view=now')).length, 0);

      assert.equal(await page.getByRole('button', { name: 'Control menu' }).count(), 1);
      assert.equal(await page.getByRole('button', { name: 'Stop agents' }).count(), 1);
      assert.equal(await page.getByRole('link', { name: 'Agents · 3 working' }).count(), 1);
      assert.equal(await page.locator('.utb .utb-more').count(), 1);
      const tabHrefs = await page.locator('.sub-tabs a.sub-tab').evaluateAll(els => els.map(a => a.getAttribute('href')));
      assert.deepEqual(tabHrefs, ['/', '/agents', '/releases', '/steps', '/usage', '/system', '/previews']);
      assert.equal(await page.locator('.sub-tabs a.sub-tab[href="/system"] .cnt').count(), 0, 'System tab must omit badge when system_count is absent');
      assert.equal(await page.locator('.sub-tabs a.sub-tab[href="/previews"] .cnt').count(), 0, 'Previews tab must omit an absent count');
      for (const href of tabHrefs) assert.ok(ALLOWED_DESTINATIONS.has(href), 'Tab route must be served: ' + href);
      assert.equal(await page.locator('.sub-tabs button').count(), 0, 'Section tabs must be native links');
      assert.equal(await page.locator('a.utb-ctl-main').getAttribute('href'), '/agents');

      // a2.1: both Dashboard entry points for an owner step link directly to /steps/<id>
      assert.equal(await page.locator('[data-wait-kind="step"] a.wait-act').getAttribute('href'), '/steps/control-proof');
      await page.locator('.utb-inbox').click();
      await page.locator('[data-inbox]').waitFor();
      assert.equal(await page.locator('[data-inbox] a[data-inbox-row="card"]').getAttribute('href'), '/steps/control-proof');
      await page.keyboard.press('Escape');

      // a2.12: Shipped today KPI links directly to /releases?today=1 without altering typography
      const kpiToday = page.locator('a.kpi-card[data-kpi-shipped-today]');
      assert.equal(await kpiToday.getAttribute('href'), '/releases?today=1');
      assert.equal(await kpiToday.evaluate(el => getComputedStyle(el).textDecorationLine), 'none');
      await kpiToday.focus();
      assert.equal(await page.evaluate(() => document.activeElement?.getAttribute('data-focus-id')), 'kpi-shipped-today');

      // Typed-word command DRAINED cannot trigger Copy or send
      const typed = page.locator('[data-typed-word="1"]');
      assert.equal(await typed.count(), 1);
      assert.equal(await typed.locator('kbd.typed-w').textContent(), 'DRAINED');
      assert.equal(await typed.locator('button, a, [data-dashboard-copy]').count(), 0);

      // Narrow (< 600px) Switch page menu & Fold board checks
      if (screen[0] < 600) {
        const placeToggle = page.locator('[data-place-toggle]');
        const placeMenu = page.locator('[data-place-menu]');
        assert.equal(await placeToggle.isVisible(), true);
        assert.equal(await placeMenu.isVisible(), false);
        await placeToggle.click();
        assert.equal(await placeMenu.isVisible(), true);
        const placeHrefs = await placeMenu.locator('a.menu-item').evaluateAll(els => els.map(a => a.getAttribute('href')));
        assert.deepEqual(placeHrefs, ['/', '/browser', '/phone']);
        for (const href of placeHrefs) assert.ok(ALLOWED_DESTINATIONS.has(href));
        await page.keyboard.press('Escape');
        assert.equal(await placeMenu.isVisible(), false);
        assert.equal(await placeToggle.evaluate(node => document.activeElement === node), true);

        const fold = page.locator('[data-fold-board]');
        const summary = fold.locator('summary');
        const cards = fold.locator('.dash-fold-body');
        assert.equal(await cards.isVisible(), false);
        await summary.click();
        assert.equal(await cards.isVisible(), true);
        await summary.click();
        assert.equal(await cards.isVisible(), false);

        // Unfolding wide after closing on cover exposes both cards; folding back restores narrow preference
        if (screen[0] === 411) {
          await page.setViewportSize({ width: 1440, height: 900 });
          await page.waitForFunction(() => document.querySelector('[data-fold-board]')?.open === true);
          assert.equal(await cards.isVisible(), true);
          await page.setViewportSize({ width: 411, height: 793 });
          await page.waitForFunction(() => document.querySelector('[data-fold-board]')?.open === false);
          assert.equal(await cards.isVisible(), false);
        }
      } else {
        const navHrefs = await page.locator('.utb-nav a.utb-link').evaluateAll(els => els.map(a => a.getAttribute('href')));
        assert.deepEqual(navHrefs, ['/', '/browser', '/phone']);
      }

      // Actual hit-testing on the 200-char prompt Copy button (proving no right-edge clipping on cover or desk)
      const promptCopy = page.getByRole('button', { name: 'Copy prompt · for ' + LONG_RECIPIENT, exact: true });
      assert.equal(await promptCopy.count(), 1);
      await promptCopy.scrollIntoViewIfNeeded();
      const hitCheck = await promptCopy.evaluate(btn => {
        const r = btn.getBoundingClientRect();
        const cardRect = btn.closest('.wait-card').getBoundingClientRect();
        const cx = r.left + r.width / 2;
        const cy = r.top + r.height / 2;
        const hit = document.elementFromPoint(cx, cy);
        return {
          withinCard: r.left >= cardRect.left - 1 && r.right <= cardRect.right + 1,
          withinViewport: r.left >= 0 && r.right <= window.innerWidth + 1,
          reachable: Boolean(hit && (hit === btn || btn.contains(hit))),
        };
      });
      assert.deepEqual(hitCheck, { withinCard: true, withinViewport: true, reachable: true }, screen.join('×') + ' long prompt hit test');

      const result = await page.evaluate(touch => {
        const root = document.querySelector('[data-page-root]');
        const area = node => node.getBoundingClientRect();
        const visible = node => area(node).width > 0 && area(node).height > 0 && getComputedStyle(node).visibility === 'visible';
        const issues = [];
        if (root.scrollWidth > root.clientWidth + 1) issues.push('Dashboard overflows horizontally');
        const parts = [...root.querySelectorAll('.dash :is(.badge, .st, .btn, .brand-btn, .wait-act, .chip, .qh-ctl)')].filter(visible);
        const states = parts.filter(node => node.matches('.badge,.st'));
        const buttons = parts.filter(node => node.matches('.btn,.brand-btn,.wait-act'));
        for (const part of parts) {
          const words = (part.getAttribute('aria-label') || part.textContent).trim();
          if ([...part.parentElement.childNodes].some(node => node.nodeType === Node.TEXT_NODE && node.textContent.trim())) {
            issues.push('I8 text run contains ' + words);
          }
          if (part.matches('.badge,.st')) {
            const bare = words.replace(/\b(?:(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) )?\d{1,2}:\d{2}\b/g, '')
              .replace(/\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) \d{1,2}\b/g, '').trim();
            if (bare.split(/\s+/).filter(Boolean).length > 4 || /[:;]/.test(bare) || part.scrollWidth > part.clientWidth + 1) {
              issues.push('I8 clipped or long status ' + words);
            }
            if (!part.querySelector('.sg[aria-hidden="true"]')) issues.push('Missing status shape for ' + words);
          }
          if (!part.matches('.btn,.brand-btn,.wait-act')) continue;
          const cs = getComputedStyle(part);
          const want = part.matches('.sm') ? 22 : 24;
          if (Math.abs(area(part).height - want) > 0.5) issues.push('I11 ' + words.slice(0, 30) + ' is ' + area(part).height + 'px, expected ' + want);
          if (Math.abs(parseFloat(cs.paddingLeft) - (part.matches('.sm') ? 7 : 8)) > 0.5) {
            issues.push('I11 padding on ' + words.slice(0, 30));
          }
        }
        return { issues, states: states.length, buttons: buttons.length };
      }, hasTouch);
      assert.ok(result.states > 0 && result.buttons > 0, screen.join('×') + ' exercised both status shapes and buttons');
      assert.deepEqual(result.issues, [], screen.join('×'));
      if (hasTouch) {
        const compact = await compactTouchLayout(page, {
          root: '[data-page-root]', controls: '.dash :is(.btn, .brand-btn, .wait-act, .qh-ctl)',
        });
        assert.ok(compact.n.controls > 0);
        assert.deepEqual(compact.faults, []);
      }
      const cdp = await context.newCDPSession(page);
      await cdp.send('DOM.enable');
      await cdp.send('CSS.enable');
      const { root } = await cdp.send('DOM.getDocument');
      const { nodeId } = await cdp.send('DOM.querySelector', { nodeId: root.nodeId, selector: '.tl-name' });
      const { fonts } = await cdp.send('CSS.getPlatformFontsForNode', { nodeId });
      assert.equal(fonts.sort((a, b) => b.glyphCount - a.glyphCount)[0]?.familyName, font, screen.join('×'));
      await cdp.detach();
      assert.deepEqual(diagnostics.all(), []);
    } finally {
      await context.close();
    }
  }
}

// ---- Scenario 4: D40 card rows, detached/unknown sleeping states, true totals, native /releases link, prepared/published chart ----
async function checkCardRows(browser) {
  resetHandlers();
  const { page, context, diagnostics } = await openPage(browser, [1440, 900], false);
  try {
    const lengths = [[4, 4], [5, 5], [6, 6], [0, 6], [6, 0]];
    const previousDay = new Date(FIXTURE_CLOCK.epochMs - 86_400_000).toISOString().slice(0, 10);
    for (const [index, [sleepingLength, releasesLength]] of lengths.entries()) {
      const sleeping = fixture.dashboard.sleeping.slice(0, sleepingLength).map(row => ({
        repo: row.repo,
        worktree: row.branch,
        branch: row.branch,
        ahead: row.add,
        behind: row.del,
        verdict: row.merged ? 'merged' : 'to_land',
        age: row.age,
      }));
      const releases = fixture.dashboard.releases.slice(0, releasesLength).map((row, idx) => ({
        id: 'omctl:' + row.v,
        product: 'OS',
        version: row.v,
        summary: row.iss,
        date: DAY,
        publication: idx === 0 ? 'prepared' : idx === 1 ? 'published' : 'unknown',
      }));
      boardRead = {
        ...baseBoard(),
        build: [{
          ...baseBoard().build[0],
          sleeping_work: { total: sleepingLength, complete: true, rows: sleeping },
          release_rows: releases,
          release_rows_omitted: 0,
          shipped_14d: index === 1 ? [{ date: previousDay, dev: 1, train: 0 }] : undefined,
        }],
      };
      await assertDashboard(page, pageUrl + '&load=' + index);
      // Only receipts count as installs; a day without one says so.
      if (releasesLength >= 3) {
        const expected = `${index === 1 ? 1 : 0} recorded on dev · no install data today · install history incomplete`;
        assert.equal(await page.locator('[data-shipped-panel] .hd-r').textContent(), expected);
      }
      // Sleeping work card
      {
        const card = page.locator('[data-sleeping-card]');
        const rows = card.locator('.data-row');
        const button = card.locator('button[data-show-all="sleeping"]');
        assert.equal(await rows.count(), Math.min(5, sleepingLength));
        assert.equal(await button.count(), sleepingLength > 5 ? 1 : 0);
        assert.equal(await card.locator('.dash-quiet-line').count(), sleepingLength === 0 ? 1 : 0);
        if (sleepingLength > 5) {
          assert.equal(await button.textContent(), 'Show all ' + sleepingLength);
          await button.click();
          assert.equal(await rows.count(), sleepingLength);
          await button.click();
          assert.equal(await rows.count(), 5);
        }
        if (sleepingLength && releasesLength === 0) {
          const missingRoom = await card.evaluate(node => node.parentElement.clientWidth - node.clientWidth);
          assert.ok(missingRoom <= 2, 'sleeping takes the whole row when neighbour is empty');
        }
      }
      // Releases card: All N releases is a native link to /releases
      {
        const card = page.locator('[data-releases-card]');
        const rows = card.locator('.data-row');
        const link = card.locator('a[data-show-all="releases"]');
        assert.equal(await rows.count(), Math.min(5, releasesLength));
        assert.equal(await link.count(), releasesLength > 5 ? 1 : 0);
        assert.equal(await card.locator('.dash-quiet-line').count(), releasesLength === 0 ? 1 : 0);
        if (releasesLength > 5) {
          assert.equal(await link.textContent(), 'All ' + releasesLength + ' releases');
          assert.equal(await link.getAttribute('href'), '/releases');
          await page.setViewportSize({ width: 411, height: 793 });
          assert.equal(await link.textContent(), 'All ' + releasesLength + ' releases');
          await page.setViewportSize({ width: 1440, height: 900 });
        }
        if (releasesLength && sleepingLength === 0) {
          const missingRoom = await card.evaluate(node => node.parentElement.clientWidth - node.clientWidth);
          assert.ok(missingRoom <= 2, 'releases takes the whole row when neighbour is empty');
        }
      }
    }

    // Detached & unknown sleeping states + real producer _page_catalog dropping Orca rows (a11.8) + following /releases link
    const fittedCatalog = runProducer(`
from om_work import board as ob
day = ${JSON.stringify(DAY)}
om_rows = [
    {'id': 'omctl:' + r['v'], 'product': 'OS', 'version': r['v'], 'summary': r['iss'], 'date': day, 'publication': 'published'}
    for r in json.loads(${JSON.stringify(JSON.stringify(fixture.dashboard.releases.slice(0, 6)))})
]
om_rows[0] = {
    **om_rows[0],
    'title': 'Unified top bar alignment',
    'summary': 'Multi-line changelog prose that must not render when issue_names is present.',
    'issues': ['#762', '#763'],
    'issue_names': {'#762': 'Status line aligned'},
}
om_rows[1] = {
    **om_rows[1],
    'summary': 'Unnamed ref changelog prose that must not render on Dashboard.',
    'issues': ['#755'],
}
om_rows[2] = {
    **om_rows[2],
    'summary': 'Missing metadata changelog prose that must not render on Dashboard.',
    'issues': [],
}
om_rows[3] = {
    **om_rows[3],
    'summary': '#748 (Agent Map legend (below))',
    'issues': [],
}
orca_rows = [
    {'id': f'orca:1.{20 - i}.0', 'product': 'Orca', 'version': f'1.{20 - i}.0', 'summary': 'Orca update ' + ('x' * 200), 'date': day}
    for i in range(15)
]
room = ob._page_extra_size({'release_rows': om_rows, 'release_rows_omitted': 15}) + 20
print(json.dumps(ob._page_catalog(om_rows + orca_rows, room)))
`);
    assert.equal(fittedCatalog.release_rows.filter(r => r.product === 'OS').length, 6);
    assert.ok(fittedCatalog.release_rows_omitted > 0, 'Real _page_catalog must drop Orca rows');

    boardRead = {
      ...baseBoard(),
      build: [{
        ...baseBoard().build[0],
        sleeping_work: {
          total: 12,
          complete: false,
          rows: [
            { repo: 'os', worktree: 'detached-wt', branch: '', ahead: null, behind: null, verdict: 'detached' },
            { repo: 'os', worktree: 'unknown-wt', branch: 'feat/unknown', ahead: null, behind: null, verdict: 'unknown' },
            ...fixture.dashboard.sleeping.slice(0, 4).map(row => ({
              repo: row.repo, worktree: row.branch, branch: row.branch, ahead: row.add, behind: row.del,
              verdict: row.merged ? 'merged' : 'to_land',
            })),
          ],
        },
        release_rows: fittedCatalog.release_rows,
        release_rows_omitted: fittedCatalog.release_rows_omitted,
        shipped_14d: [{ date: DAY, dev: 7, train: 3 }],
      }],
    };
    await assertDashboard(page, pageUrl + '&load=clipped');
    const sleepCard = page.locator('[data-sleeping-card]');
    assert.equal(await sleepCard.locator('.hd-n').textContent(), '12');
    assert.equal(await sleepCard.locator('button[data-show-all="sleeping"]').textContent(), 'Show 6 of 12');
    await sleepCard.locator('button[data-show-all="sleeping"]').click();
    const detachedRow = sleepCard.locator('.data-row', { hasText: 'detached-wt' });
    assert.match(await detachedRow.textContent(), /detached/);
    assert.doesNotMatch(await detachedRow.textContent(), /not merged/);
    const unknownRow = sleepCard.locator('.data-row', { hasText: 'feat/unknown' });
    assert.match(await unknownRow.textContent(), /status unknown/);
    assert.doesNotMatch(await unknownRow.textContent(), /not merged/);

    // a11.8: OS releases count must NOT add cross-product Orca omission (6+, never 21); honest Show all label
    const relCard = page.locator('[data-releases-card]');
    assert.equal(await relCard.locator('.hd-n').textContent(), '6+ recent');
    assert.equal(await page.locator('.sub-tabs a[href="/releases"] .cnt').textContent(), '7');
    assert.doesNotMatch(await relCard.textContent(), /\b21\b/);
    // #996 item 7: Dashboard Releases card renders compact #N (Title) / #N / neutral fallback, never prose, while keeping legacy labels.
    const relRows = relCard.locator('.data-row');
    const firstRelText = await relRows.nth(0).textContent();
    assert.match(firstRelText, /#762 \(Status line aligned\) · #763/);
    assert.doesNotMatch(firstRelText, /Multi-line changelog prose/);
    const secondRelText = await relRows.nth(1).textContent();
    assert.match(secondRelText, /#755/);
    assert.doesNotMatch(secondRelText, /Unnamed ref changelog prose/);
    const thirdRelText = await relRows.nth(2).textContent();
    assert.match(thirdRelText, /OS release/);
    assert.doesNotMatch(thirdRelText, /Missing metadata changelog prose/);
    const fourthRelText = await relRows.nth(3).textContent();
    assert.match(fourthRelText, /#748 \(Agent Map legend \(below\)\)/);
    const relLink = relCard.locator('a[data-show-all="releases"]');
    assert.equal(await relLink.textContent(), 'Show all releases');
    assert.equal(await relLink.getAttribute('href'), '/releases');

    // a11.9: explicit producer unavailable sleeping_work ledger displays unavailable (no known zero)
    boardRead = {
      ...baseBoard(),
      build: [{
        ...baseBoard().build[0],
        sleeping_work: {
          total: 0, to_land: 0, orphans: 0, stale_base: 0, merged: 0, unknown: 0,
          complete: false, failed_repos: [], unavailable: true,
          gap: 'Sleeping work: Git scan skipped after native-read halt; cached reading unavailable',
          rows: [],
        },
        release_rows: fittedCatalog.release_rows,
        release_rows_omitted: fittedCatalog.release_rows_omitted,
      }],
    };
    await assertDashboard(page, pageUrl + '&load=sleep-unavail');
    assert.equal(await sleepCard.getAttribute('data-sleeping-unavailable'), '1');
    assert.equal(await sleepCard.locator('.hd-n').textContent(), '—');
    assert.match(await sleepCard.textContent(), /unavailable/i);
    assert.doesNotMatch(await sleepCard.textContent(), /No sleeping worktrees/);
    assert.match(await page.locator('[data-fold-board] > summary').textContent(), /Sleeping work \(unavailable\)/);
    assert.match(await page.locator('.ver-row').textContent(), /sleeping\s*unavailable/i);

    // a11.9: real producer fitter (_attach_sleeping_work) omitting sleeping_work under tight budget also shows unavailable
    const fittedOutBoard = runProducer(`
from om_work import projection as proj
section = {'work': [], 'agents': [], 'steps': [], 'build': [{'stale': False}]}
sw = {'total': 3, 'complete': True, 'rows': [{'repo': 'os', 'worktree': 'w', 'branch': 'b', 'ahead': 1, 'behind': 0, 'verdict': 'to_land'}]}
proj._attach_sleeping_work(section, sw, budget=10, compact=True)
assert 'sleeping_work' not in section['build'][0]
print(json.dumps(section['build'][0]))
`);
    boardRead = {
      ...baseBoard(),
      build: [{
        ...baseBoard().build[0],
        ...fittedOutBoard,
        release_rows: fittedCatalog.release_rows,
        release_rows_omitted: fittedCatalog.release_rows_omitted,
      }],
    };
    delete boardRead.build[0].sleeping_work;
    await assertDashboard(page, pageUrl + '&load=sleep-fitted-out');
    assert.equal(await sleepCard.getAttribute('data-sleeping-unavailable'), '1');
    assert.equal(await sleepCard.locator('.hd-n').textContent(), '—');
    assert.match(await sleepCard.textContent(), /Sleeping work unavailable/);
    assert.doesNotMatch(await sleepCard.textContent(), /No sleeping worktrees/);
    assert.match(await page.locator('[data-fold-board] > summary').textContent(), /Sleeping work \(unavailable\)/);

    // Follow /releases native link
    await Promise.all([page.waitForURL(origin + '/releases'), page.locator('[data-releases-card] a[data-show-all="releases"]').click()]);
    assert.equal(await page.locator('[data-route-landing="/releases"]').count(), 1);
    assert.deepEqual(diagnostics.all(), []);
  } finally {
    await context.close();
  }
}

// ---- Scenario 5: Waiting panel, real producer answers (2150 + DEL + hidden proof, a11.1), #810 not_delivered, typed word, refresh+focus, a11.5 height/scroll ----
async function checkWaiting(browser, screen, hasTouch) {
  resetHandlers();
  const produced = runProducer(`
import pathlib, tempfile, types
from unittest.mock import patch
import om_admin_store as st
from om_owner_requests import Requests
from om_work import board as ob, status

now = ${NOW_SEC}
owner = 123456789
parts = [
    {'kind': 'instruction', 'text': 'Check < & " first.'},
    {'kind': 'command', 'where': 'dev terminal', 'text': 'omctl help'},
    {'kind': 'command', 'where': 'dev terminal', 'text': 'REPLACE'},
    {'kind': 'prompt', 'to': ${JSON.stringify(LONG_RECIPIENT)}, 'text': 'Read the result.'},
]
with tempfile.TemporaryDirectory() as d:
    root = pathlib.Path(d)
    store = st.Store(root / 'admin', root / 'anchor')
    store.init()
    def mk_req(t, q, card_parts=None):
        reqs = Requests(store, clock=lambda: t)
        kw = {'parts': card_parts} if card_parts is not None else {}
        row = reqs.create(thread={'route': 'standalone', 'project': 'os', 'task': 'fixture'},
                          source={'kind': 'orca'}, reference='ref-' + str(t), question=q,
                          expires_in_s=3600, epoch=1, **kw)
        reqs.claim_card(row['id'])
        return reqs, row

    # 1. A stored older card retains its shell-command copy button across refreshes.
    with patch('om_owner_requests._check_new_card_wording'):
        reqs1, r1 = mk_req(now - 300, 'Open card fixture?', card_parts=parts)
    r1 = reqs1.bind_card(r1['id'], nonce=r1['card']['nonce'], message_id=101, owner=owner, destination_verified=True)

    # 2. Real #810 not_delivered card (unconfirmed send receipt past grace)
    reqs2, r2 = mk_req(now - 400, 'Undelivered card fixture?')
    r2['card'].update(status='unknown', owner=None, message_id=None)
    reqs2._save(r2)

    # 3. Real writer-admitted answers: 2,150-char, internal DEL (U+007F), 5 intermediate, and 8th hidden history row
    def mk_ans(t, q, mid, ans):
        reqs, r = mk_req(t - 100, q)
        r = reqs.bind_card(r['id'], nonce=r['card']['nonce'], message_id=mid, owner=owner, destination_verified=True)
        live_snap = dict(r)
        Requests(store, clock=lambda: t).answer(
            nonce=r['card']['nonce'], message_id=mid, owner=owner, chat=owner,
            source={'kind': 'telegram', 'update_id': mid + 1000, 'message_id': mid + 1, 'date': t},
            answer=ans,
        )
        return live_snap

    snap_long = mk_ans(now - 10, 'Answered long card fixture?', 201, 'L' * 2150)
    snap_del = mk_ans(now - 15, 'Answered DEL card fixture?', 202, 'Approve\\x7fwith DEL')
    for i in range(5):
        mk_ans(now - 20 - i * 5, f'Answered question {i + 1}?', 210 + i, f'Answer {i + 1}')
    snap_old = mk_ans(now - 90, 'Answered beyond five fixture?', 220, 'Oldest hidden answer')

    with patch('om_admin.owner_telegram_id', return_value=str(owner)):
        answers_doc = status.stored_owner_answers(store, clock=lambda: now)
        sources = status.Sources(types.SimpleNamespace(store=store))
        sources.page_owner_requests = [r1, r2, snap_long, snap_del, snap_old]
        view_both = ob._view_owner_cards(sources, [], now=now, stale=False, verify_bindings=False)
        sources_only_undelivered = status.Sources(types.SimpleNamespace(store=store))
        sources_only_undelivered.page_owner_requests = [r2]
        view_undelivered_only = ob._view_owner_cards(sources_only_undelivered, [], now=now, stale=False, verify_bindings=False)
    for c in view_both['cards']:
        if c['title'] == 'Open card fixture?':
            c['work_id'] = ${JSON.stringify(id)}
    view_both['telegram_url'] = 'https://t.me/CeFixtureBot'
    view_undelivered_only['telegram_url'] = 'https://t.me/CeFixtureBot'
    print(json.dumps({
        'needsBoth': view_both,
        'needsUndeliveredOnly': view_undelivered_only,
        'answersDoc': answers_doc,
    }))
`);
  assert.equal(produced.answersDoc.answers.length, 8);
  assert.ok(produced.answersDoc.answers.some(a => a.answer.includes('\u007f')), 'Real writer must admit internal DEL U+007F');
  assert.ok(produced.needsBoth.cards.some(c => c.not_delivered === true), 'Real Board producer must emit not_delivered:true');

  // Build a taller timeline fixture (5 rows) for the room-allows cap check alongside the empty-timeline check
  const tallTimelineRows = Array.from({ length: 5 }, (_, i) => ({
    id: i === 0 ? id : `os#${820 + i}`,
    repo: sample.repo,
    item: i === 0 ? sample.id : `Active timeline item ${i}`,
    stage: 'working',
    status: 'Working',
  }));
  const tallTimelineWork = Object.fromEntries(tallTimelineRows.map(r => [r.id, {
    events: [],
    segments: [{ state: 'working', source: 'report', start_at: DAY + 'T10:00:00+08:00', end_at: DAY + 'T15:00:00+08:00', started_before_day: false }],
    earlier_unavailable: false,
    binding_unavailable: false,
    omitted_events: 0,
  }]));

  const { page, context, diagnostics } = await openPage(browser, screen, hasTouch);
  try {
    await page.clock.install({ time: new Date(FIXTURE_CLOCK.iso) });
    const steps = Array.from({ length: 7 }, (_, index) => ({
      id: 'open-' + index, title: 'Open step ' + index, from: 'Director', status: 'open', created: FIXTURE_CLOCK.iso, blocker: '',
      parts: [{ kind: 'instruction', text: 'Read this step.' }],
    }));
    boardRead = {
      ...baseBoard(),
      work: [...tallTimelineRows, ...baseBoard().work.slice(1)],
      steps: [...steps, { ...steps[0], id: 'closed', title: 'Closed step fixture', status: 'done', _updated: FIXTURE_CLOCK.iso }],
      build: [{
        ...baseBoard().build[0],
        timeline: { work: tallTimelineWork },
        needs_you: produced.needsBoth,
        telegram_until: NOW_SEC + 3600,
      }],
    };
    // Add one synthetic >2400-char row alongside the 8 real producer-generated answers to verify upper bound rejection too
    answersEnvelope = {
      ...produced.answersDoc,
      answers: [
        ...produced.answersDoc.answers,
        { title: 'Over 2400 rejected', answer: 'X'.repeat(2401), answered_at: NOW_SEC - 12, state: 'delivered', delivery_status: 'delivered', overdue: false },
      ],
    };

    await assertDashboard(page, pageUrl);
    assert.deepEqual(apiRequests.filter(r => r.includes('view=board')), ['/api/om?view=board']);
    assert.equal(apiRequests.filter(r => r.includes('view=now')).length, 0);

    const panel = page.locator('[data-wait-panel]');
    const cards = panel.locator('.wait-card');
    const renderedCard = panel.locator('[data-wait-kind="card"]');
    const undeliveredBox = panel.locator('[data-undelivered-cards]');
    const timeline = page.locator('[data-timeline-panel]');
    const scroll = panel.locator('.wait-scroll');
    // 1 admitted open card (3 answered suppressed: 2150-char + DEL U+007F + 8th-row hidden proof; 1 not_delivered excluded) + 7 open steps = 8
    assert.equal(await cards.count(), 8);
    assert.equal(await renderedCard.count(), 1);
    const requester = panel.locator('[data-dashboard-row="owner:open-0"] .wait-card-meta');
    assert.match((await requester.textContent()).replace(/\s+/g, ' '), /^Asked by Director\b/);
    assert.equal(await requester.locator('.m-star[data-rm="★"]').count(), 1);
    assert.equal(await page.locator('[data-needs-you]').getAttribute('data-needs-you'), '8');
    assert.equal(await page.locator('.sub-tabs a[href="/steps"] .cnt').textContent(), '11');
    assert.equal(await renderedCard.locator('[data-part="instruction"]').first().textContent(), 'Check < & " first.');
    assert.equal(await renderedCard.getByRole('button', { name: 'Copy command', exact: true }).count(), 1);
    assert.equal(await renderedCard.getByRole('button', { name: 'Copy prompt · for ' + LONG_RECIPIENT, exact: true }).count(), 1);
    assert.equal(await renderedCard.locator('[data-typed-word="1"] kbd.typed-w').textContent(), 'REPLACE');
    assert.equal(await renderedCard.locator('[data-typed-word="1"] button').count(), 0);
    assert.doesNotMatch(await scroll.textContent(), /Answered long card fixture|Answered DEL card fixture|Answered beyond five fixture|Undelivered card fixture|Closed step fixture/);
    // #810: Distinct undelivered group consistent with Steps page, excluded from actionable counts and with NO Telegram action
    assert.equal(await undeliveredBox.count(), 1);
    assert.match(await undeliveredBox.textContent(), /Telegram cards not delivered/);
    assert.match(await undeliveredBox.textContent(), /Undelivered card fixture\?/);
    assert.equal(await undeliveredBox.locator('[data-identity="telegram"], a, button').count(), 0);
    assert.equal(await renderedCard.locator('a.brand-btn[data-identity="telegram"]').count(), 1);
    assert.ok((await panel.boundingBox()).height <= (await timeline.boundingBox()).height + 1);

    // Hit-test the long prompt copy button inside the waiting scroll container on cover/desktop
    const promptBtn = renderedCard.getByRole('button', { name: 'Copy prompt · for ' + LONG_RECIPIENT, exact: true });
    await promptBtn.scrollIntoViewIfNeeded();
    const hitPrompt = await promptBtn.evaluate(btn => {
      const r = btn.getBoundingClientRect();
      const s = btn.closest('.wait-scroll').getBoundingClientRect();
      const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
      return r.right <= s.right + 1 && Boolean(hit && (hit === btn || btn.contains(hit)));
    });
    assert.equal(hitPrompt, true, 'Long prompt button must be hit-testable inside wait-scroll');

    const answers = panel.locator('[data-recent-answers]');
    assert.equal(await answers.getAttribute('open'), null);
    assert.match(await answers.locator('summary').textContent(), /Recent answers · 5 of 8/);
    const answerRows = answers.locator('.ans-row');
    assert.equal(await answerRows.count(), 5);
    assert.equal(await answerRows.first().isVisible(), false);

    // Open Show numbers on desktop Dashboard and confirm it survives the active refresh alongside wait-scroll state.
    if (!hasTouch) {
      const shipNumsSummary = page.locator('[data-shipped-panel] details.ship-nums > summary');
      await shipNumsSummary.click();
      assert.equal(await page.locator('[data-shipped-panel] details.ship-nums').evaluate(el => el.open), true);
    }

    // Focus a command copy button, scroll wait-scroll, then hold a CHANGED active refresh (must use fresh=1)
    const cmdCopy = renderedCard.getByRole('button', { name: 'Copy command', exact: true });
    await cmdCopy.focus();
    const scrollTop = await scroll.evaluate(node => { node.scrollTop = 20; return node.scrollTop; });
    assert.ok(scrollTop > 0);
    let releaseBoard;
    const held = new Promise(resolve => { releaseBoard = resolve; });
    const refreshRequested = new Promise(resolve => {
      boardHandler = (url, reply) => {
        resolve(url.pathname + url.search);
        held.then(() => {
          const nextBoard = structuredClone(boardRead);
          nextBoard.steps.push({
            id: 'open-added', title: 'Changed refresh step', status: 'open', created: FIXTURE_CLOCK.iso, blocker: '',
            parts: [{ kind: 'instruction', text: 'New step after refresh.' }],
          });
          reply(200, { ok: true, snapshot: 'fresh', board: nextBoard });
        });
      };
    });
    await page.clock.fastForward(30000);
    await page.waitForFunction(() => /Updating…/.test(document.querySelector('.utb-status')?.textContent ?? ''));
    assert.equal(await refreshRequested, '/api/om?view=board&fresh=1', 'Active refresh must request fresh=1');
    assert.equal(await cards.count(), 8);
    assert.equal(await timeline.locator('.tl-row').count(), 5);
    releaseBoard();
    // Wait for both board and answers fetches to settle (/updated/) so a trailing answers redraw
    // cannot detach the copy button handle between locator resolution and activeElement evaluation.
    await page.waitForFunction(() => document.querySelectorAll('[data-wait-panel] .wait-card').length === 9
      && /updated/.test(document.querySelector('.utb-status')?.textContent ?? ''));
    boardHandler = null;
    assert.equal(await scroll.evaluate(node => node.scrollTop), scrollTop);
    assert.equal(await renderedCard.getByRole('button', { name: 'Copy command', exact: true }).evaluate(n => document.activeElement === n), true, 'Focus preserved on copy button across changed refresh');
    if (!hasTouch) {
      assert.equal(await page.locator('[data-shipped-panel] details.ship-nums').evaluate(el => el.open), true, 'Show numbers disclosure stays open across changed Dashboard refresh');
    }

    // Focus preservation on shipped chart day bar and Show numbers disclosure summary across ordinary Dashboard refresh
    if (!hasTouch) {
      const shipDayBar = page.locator('[data-shipped-panel] .ship-col').last();
      const wantShipDay = await shipDayBar.getAttribute('data-ship-day');
      assert.ok(wantShipDay, 'Dashboard shipped bar must carry data-ship-day');
      await shipDayBar.focus();
      await page.clock.fastForward(30000);
      await page.waitForFunction(() => /updated/.test(document.querySelector('.utb-status')?.textContent ?? ''));
      assert.equal(
        await page.evaluate(() => document.activeElement?.getAttribute('data-ship-day')),
        wantShipDay,
        'Focus preserved on shipped chart day bar across Dashboard refresh',
      );
      const shipSummary = page.locator('[data-shipped-panel] details.ship-nums > summary');
      await shipSummary.focus();
      await page.clock.fastForward(30000);
      await page.waitForFunction(() => /updated/.test(document.querySelector('.utb-status')?.textContent ?? ''));
      assert.equal(
        await page.evaluate(() => document.activeElement?.getAttribute('data-focus-id')),
        'ship-nums-summary',
        'Focus preserved on Show numbers summary across Dashboard refresh',
      );
    }

    // Focus preservation on Telegram link, section tab, and open top-bar inbox row across refresh
    const tgLink = renderedCard.locator('a.brand-btn[data-identity="telegram"]');
    await tgLink.focus();
    await page.clock.fastForward(30000);
    await page.waitForFunction(() => /updated/.test(document.querySelector('.utb-status')?.textContent ?? ''));
    assert.equal(await renderedCard.locator('a.brand-btn[data-identity="telegram"]').evaluate(n => document.activeElement === n), true, 'Focus preserved on Telegram link');

    const agentsTab = page.locator('.sub-tabs a[href="/agents"]');
    await agentsTab.focus();
    await page.clock.fastForward(30000);
    await page.waitForFunction(() => /updated/.test(document.querySelector('.utb-status')?.textContent ?? ''));
    assert.equal(await page.locator('.sub-tabs a[href="/agents"]').evaluate(n => document.activeElement === n), true, 'Focus preserved on section tab');

    await page.locator('.utb [data-inbox-toggle]').click();
    const inboxRow = page.locator('[data-inbox] a.lrow').first();
    await inboxRow.focus();
    await page.clock.fastForward(30000);
    await page.waitForFunction(() => /updated/.test(document.querySelector('.utb-status')?.textContent ?? ''));
    assert.equal(await page.locator('[data-inbox] a.lrow').first().evaluate(n => document.activeElement === n), true, 'Focus preserved on open inbox row');
    await page.keyboard.press('Escape');

    // Expand Recent answers: verify 2150-char answer AND internal DEL U+007F answer rendered, 2401-char rejected
    await answers.locator('summary').click();
    assert.equal(await answerRows.first().isVisible(), true);
    const firstAnsText = await answerRows.first().locator('.ans-a').textContent();
    assert.equal(firstAnsText.length, 2150);
    const secondAnsText = await answerRows.nth(1).locator('.ans-a').textContent();
    assert.equal(secondAnsText, 'Approve\u007fwith DEL');

    // #810 alone: undelivered-only board with telegram_url present -> 0 actionable counts and ZERO Telegram action anywhere
    boardRead = {
      ...baseBoard(),
      work: [...tallTimelineRows, ...baseBoard().work.slice(1)],
      steps: [],
      build: [{
        ...baseBoard().build[0],
        timeline: { work: tallTimelineWork },
        needs_you: produced.needsUndeliveredOnly,
        telegram_until: NOW_SEC + 3600,
      }],
    };
    await page.clock.fastForward(30000);
    await page.waitForFunction(() => document.querySelectorAll('[data-wait-panel] [data-wait-empty]').length === 1
      && /updated/.test(document.querySelector('.utb-status')?.textContent ?? ''));
    assert.equal(await page.locator('[data-needs-you]').getAttribute('data-needs-you'), '0');
    assert.equal(await page.locator('.sub-tabs a[href="/steps"] .cnt').textContent(), '0');
    assert.equal(await page.locator('.utb-inbox').getAttribute('data-inbox-count'), '0');
    assert.equal(await undeliveredBox.count(), 1);
    assert.equal(await panel.locator('[data-identity="telegram"]').count(), 0, 'Undelivered-only card must never receive Telegram action');
    assert.doesNotMatch(await panel.textContent(), /Answer in Telegram/);

    // a11.5 part 1: Zero open items + tall timeline (room allows) -> stays capped to timeline height AND readable/scrollable
    boardRead = {
      ...baseBoard(),
      work: [...tallTimelineRows, ...baseBoard().work.slice(1)],
      steps: [],
      build: [{
        ...baseBoard().build[0],
        timeline: { work: tallTimelineWork },
        needs_you: { coverage: 'complete', omitted_cards: 0, cards: [] },
      }],
    };
    await page.clock.fastForward(30000);
    await page.waitForFunction(() => document.querySelectorAll('[data-undelivered-cards]').length === 0
      && /updated/.test(document.querySelector('.utb-status')?.textContent ?? ''));
    assert.equal(await answers.getAttribute('open'), '');
    assert.ok((await panel.boundingBox()).height <= (await timeline.boundingBox()).height + 1, 'Zero-wait expanded history stays capped when timeline has room');
    const ansScroll = answers.locator('[data-scroll-key="ans-scroll"]');
    const tallMetrics = await ansScroll.evaluate(el => {
      el.scrollTop = 40;
      return { clientHeight: el.clientHeight, scrollHeight: el.scrollHeight, scrollTop: el.scrollTop };
    });
    assert.ok(tallMetrics.clientHeight >= 120, 'Expanded Recent answers must have readable height when room allows');
    assert.ok(tallMetrics.scrollHeight > tallMetrics.clientHeight && tallMetrics.scrollTop > 0, 'Expanded Recent answers must scroll');

    // a11.5 part 2: Empty timeline (~70px) + zero open items -> Recent answers still has usable expanded height & scrolls on desk and touch
    boardRead = {
      ...baseBoard(),
      work: [],
      steps: [],
      build: [{
        ...baseBoard().build[0],
        timeline: { work: {} },
        needs_you: { coverage: 'complete', omitted_cards: 0, cards: [] },
      }],
    };
    await page.clock.fastForward(30000);
    await page.waitForFunction(() => document.querySelectorAll('[data-timeline-panel] .tl-row').length === 0
      && /updated/.test(document.querySelector('.utb-status')?.textContent ?? ''));
    const emptyTlHeight = (await timeline.boundingBox()).height;
    assert.ok(emptyTlHeight < 95, 'Empty timeline fixture should be compact (~70px), got ' + emptyTlHeight);
    assert.equal(await answers.getAttribute('open'), '');
    const emptyMetrics = await ansScroll.evaluate(el => {
      el.scrollTop = 0;
      const box = el.getBoundingClientRect();
      const firstRow = el.querySelector('.ans-row')?.getBoundingClientRect();
      el.scrollTop = 60;
      return {
        clientHeight: el.clientHeight,
        scrollHeight: el.scrollHeight,
        scrollTop: el.scrollTop,
        firstVisible: Boolean(firstRow && firstRow.height > 0 && firstRow.bottom > box.top && firstRow.top < box.bottom),
      };
    });
    assert.ok(emptyMetrics.clientHeight >= 120, 'Empty timeline must still grant usable Recent answers height, got ' + emptyMetrics.clientHeight);
    assert.ok(emptyMetrics.scrollHeight > emptyMetrics.clientHeight, 'Long Recent answers must be bounded and scrollable on empty timeline');
    assert.ok(emptyMetrics.scrollTop > 0, 'Recent answers must actually scroll on empty timeline');
    assert.equal(emptyMetrics.firstVisible, true, 'First answer row must be readable inside expanded viewport');
    // Collapsing and re-expanding on empty timeline keeps summary visible and clickable
    await answers.locator('summary').click();
    assert.equal(await answers.getAttribute('open'), null);
    assert.equal(await answers.locator('summary').isVisible(), true, 'Recent answers summary must stay visible when collapsed on 70px timeline');
    await answers.locator('summary').click();
    assert.equal(await answers.getAttribute('open'), '');

    // A verified waiting card must remain usable while history is collapsed, even
    // when the empty timeline is shorter than the panel's headings and notices.
    await answers.locator('summary').click();
    for (const includeUndelivered of [true, false]) {
      boardRead.build[0].needs_you = {
        ...produced.needsBoth,
        cards: produced.needsBoth.cards.filter(card => includeUndelivered || !card.not_delivered),
      };
      boardRead.build[0].telegram_until = NOW_SEC + 3600;
      await page.clock.fastForward(30000);
      await renderedCard.waitFor();
      await undeliveredBox.waitFor({ state: includeUndelivered ? 'attached' : 'detached' });
      assert.equal(await answers.getAttribute('open'), null);
      assert.equal(await timeline.locator('.tl-row').count(), 0);
      const title = renderedCard.locator('.wait-card-title');
      assert.equal(await title.textContent(), 'Open card fixture?');
      assert.ok(await title.evaluate(el => {
        const scroller = el.closest('[data-scroll-key="wait-scroll"]');
        scroller.scrollTop = 0;
        const bounds = el.getBoundingClientRect();
        const viewport = scroller.getBoundingClientRect();
        return viewport.height >= 80 && bounds.top >= viewport.top && bounds.bottom <= viewport.bottom;
      }), 'Confirmed card title must be readable with history collapsed');
      const telegram = renderedCard.getByRole('link', { name: 'Answer in Telegram' });
      await telegram.click({ trial: true });
    }
    assert.deepEqual(diagnostics.all(), []);
  } finally {
    await context.close();
  }
}

// ---- Scenario 6: Lifecycle (independent delayed/denied reads, 401/403 eviction, bfcache pagehide/pageshow, transient 503, stale, expiry, single bar owner) ----
async function checkLifecycle(browser) {
  // 6a: Held first board read -> clicking top-bar inbox shows empty/loading (no sample cards/posts), zero view=now calls
  resetHandlers();
  {
    let releaseFirstBoard;
    const holdFirst = new Promise(r => { releaseFirstBoard = r; });
    boardHandler = (_url, reply) => { holdFirst.then(() => reply()); };
    const { page, context, diagnostics } = await openPage(browser, [1440, 900], false);
    try {
      await page.goto(pageUrl, { waitUntil: 'domcontentloaded' });
      await page.waitForSelector('.utb [data-inbox-toggle]');
      await page.locator('.utb [data-inbox-toggle]').click();
      const inboxText = await page.locator('[data-inbox]').textContent();
      assert.match(inboxText, /Loading Needs you/);
      assert.equal(await page.locator('[data-inbox] a.lrow').count(), 0);
      assert.equal(apiRequests.filter(r => r.includes('view=now')).length, 0);
      boardHandler = null;
      releaseFirstBoard();
      await waitForPageReady(page);
      assert.match(await page.locator('[data-inbox]').textContent(), /Nothing needs you/);
      assert.deepEqual(diagnostics.all(), []);
    } finally {
      await context.close();
    }
  }

  // 6b: Failed first read (503) shows unavailable state (not all-clear 0s / Nothing waits on you)
  resetHandlers();
  {
    boardHandler = (_url, reply) => reply(503, { ok: false, error: 'unavailable' });
    const { page, context, diagnostics } = await openPage(browser, [1440, 900], false);
    try {
      await assertDashboard(page, pageUrl);
      assert.equal(await page.locator('[data-kpi-unavailable="1"]').count(), 1);
      assert.equal(await page.locator('[data-wait-unavailable="1"]').count(), 1);
      assert.doesNotMatch(await page.locator('[data-wait-panel]').textContent(), /Nothing waits on you/);
      assert.match(await page.locator('.utb-status').textContent(), /Read failed/);
      const unexpected = diagnostics.all().filter(d => !/503|Service Unavailable/.test(d));
      assert.deepEqual(unexpected, []);
    } finally {
      await context.close();
    }
  }

  // 6c: Independent 401/403 while sibling board is held -> immediate eviction & fencing of delayed 200 board
  resetHandlers();
  {
    const proof = 'c'.repeat(64);
    const secretAnswer = 'PRIVATE_OWNER_ANSWER_ALPHA';
    boardRead = {
      ...baseBoard(),
      build: [{
        ...baseBoard().build[0],
        needs_you: {
          coverage: 'complete',
          omitted_cards: 0,
          cards: [
            { kind: 'question', title: 'Open live card', opened_at: NOW_SEC - 30, expires_at: NOW_SEC + 600, parts: [{ kind: 'command', where: 'dev', text: 'omctl help' }] },
            { kind: 'question', title: 'Already answered card', opened_at: NOW_SEC - 60, expires_at: NOW_SEC + 600, card_proof: proof },
          ],
          telegram_url: 'https://t.me/CeFixtureBot',
        },
        telegram_until: NOW_SEC + 600,
      }],
    };
    answersEnvelope = {
      coverage: 'complete',
      omitted_answers: 0,
      answers: [{
        title: 'Secret question', answer: secretAnswer, answered_at: NOW_SEC - 10,
        state: 'delivered', delivery_status: 'delivered', overdue: false, card_proof: proof,
      }],
    };
    const { page, context, diagnostics } = await openPage(browser, [1440, 900], false);
    try {
      await page.clock.install({ time: new Date(FIXTURE_CLOCK.iso) });
      await assertDashboard(page, pageUrl);
      assert.match(await page.locator('[data-recent-answers]').textContent(), new RegExp(secretAnswer));
      assert.doesNotMatch(await page.locator('[data-wait-panel]').textContent(), /Already answered card/);

      // On refresh: hold board indefinitely while answers immediately returns 401
      let releaseDelayedBoard;
      const heldBoard = new Promise(r => { releaseDelayedBoard = r; });
      boardHandler = (_url, reply) => { heldBoard.then(() => reply(200, { ok: true, snapshot: 'fresh', board: boardRead })); };
      answersHandler = (_url, reply) => reply(401, { ok: false });

      await page.clock.fastForward(30000);
      await page.waitForFunction(() => document.querySelector('[data-wait-unavailable="1"]') !== null);
      // Evicted IMMEDIATELY while board is still held!
      assert.doesNotMatch(await page.locator('body').textContent(), new RegExp(secretAnswer));
      assert.doesNotMatch(await page.locator('body').textContent(), /Already answered card/);
      assert.match(await page.locator('.utb-status').textContent(), /Session expired/);

      // Releasing delayed 200 board must be fenced and must NOT repopulate or re-expose answered card
      releaseDelayedBoard();
      await page.waitForTimeout(100);
      assert.equal(await page.locator('[data-wait-unavailable="1"]').count(), 1);
      assert.doesNotMatch(await page.locator('body').textContent(), /Already answered card/);
      const unexpected = diagnostics.all().filter(d => !/401|Unauthorized|net::ERR_ABORTED/.test(d));
      assert.deepEqual(unexpected, []);
    } finally {
      await context.close();
    }
  }

  // 6c2: 403 on answers + 503 on board immediately evicts private answer DOM/model; reversed completion keeps top bar synced
  resetHandlers();
  {
    const secretAnswer = 'PRIVATE_ANSWER_403_503';
    answersEnvelope = {
      coverage: 'complete',
      omitted_answers: 0,
      answers: [{
        title: 'Secret Q 403', answer: secretAnswer, answered_at: NOW_SEC - 10,
        state: 'delivered', delivery_status: 'delivered', overdue: false,
      }],
    };
    let releaseFirstBoard;
    const holdFirstBoard = new Promise(r => { releaseFirstBoard = r; });
    boardHandler = (_url, reply) => { holdFirstBoard.then(() => reply()); };
    const { page, context, diagnostics } = await openPage(browser, [1440, 900], false);
    try {
      await page.clock.install({ time: new Date(FIXTURE_CLOCK.iso) });
      // Reversed completion: answers 200 arrives BEFORE board 200
      const nav = page.goto(pageUrl);
      await page.waitForFunction(() => document.querySelector('.utb') !== null);
      boardHandler = null;
      releaseFirstBoard();
      await nav;
      await waitForPageReady(page);
      assert.match(await page.locator('[data-recent-answers]').textContent(), new RegExp(secretAnswer));
      assert.equal(await page.locator('.utb-inbox').getAttribute('data-inbox-count'), '0');

      // Refresh returns 503 on board AND 403 on answers -> private answer DOM evicted immediately
      boardHandler = (_url, reply) => reply(503, { ok: false });
      answersHandler = (_url, reply) => reply(403, { ok: false });
      await page.clock.fastForward(30000);
      await page.waitForFunction(() => document.querySelector('[data-wait-unavailable="1"]') !== null);
      assert.doesNotMatch(await page.locator('body').textContent(), new RegExp(secretAnswer));
      const unexpected = diagnostics.all().filter(d => !/403|Forbidden|503|Service Unavailable|net::ERR_ABORTED/.test(d));
      assert.deepEqual(unexpected, []);
    } finally {
      await context.close();
    }
  }

  // 6d: Transient 503 keeps panels mounted & disarms actions; stale snapshot disarms step copy; local card/bot expiry blocks click
  resetHandlers();
  {
    boardRead = {
      ...baseBoard(),
      steps: [{
        id: 'step-a', title: 'Step with copy', status: 'open', created: FIXTURE_CLOCK.iso, blocker: '',
        parts: [{ kind: 'command', where: 'dev', text: 'omctl help' }],
      }],
      build: [{
        ...baseBoard().build[0],
        needs_you: {
          coverage: 'complete',
          omitted_cards: 0,
          cards: [{
            kind: 'question', title: 'Expiring card', opened_at: NOW_SEC - 30, expires_at: NOW_SEC + 10,
            parts: [{ kind: 'command', where: 'dev', text: 'echo ok' }],
          }],
          telegram_url: 'https://t.me/CeFixtureBot',
        },
        telegram_until: NOW_SEC + 10,
      }],
    };
    const { page, context, diagnostics } = await openPage(browser, [1440, 900], false);
    try {
      await page.clock.install({ time: new Date(FIXTURE_CLOCK.iso) });
      await assertDashboard(page, pageUrl);
      assert.equal(await page.locator('[data-dashboard-copy]').first().isDisabled(), false);

      // Advance past card/telegram expiry (+15s) while no refresh has fired -> expired card evicted automatically
      await page.clock.fastForward(15000);
      await page.waitForFunction(() => document.querySelectorAll('[data-wait-kind="card"]').length === 0);

      // Transient 503 on refresh keeps panels mounted, marks Read failed, and disarms step copy button
      boardHandler = (_url, reply) => reply(503, { ok: false });
      await page.clock.fastForward(20000);
      await page.waitForFunction(() => /Read failed/.test(document.querySelector('.utb-status')?.textContent ?? ''));
      assert.equal(await page.locator('[data-timeline-panel] .tl-row').count(), 1, 'Transient failure must not blank timeline');
      assert.equal(await page.locator('[data-dashboard-copy]').first().isDisabled(), true, 'Transient failure must disarm copy controls');

      // Published stale snapshot also disarms step copy controls
      boardHandler = (_url, reply) => reply(200, {
        ok: true, snapshot: 'stale', board: { ...boardRead, build: [{ ...boardRead.build[0], stale: true }] },
      });
      await page.clock.fastForward(30000);
      await page.waitForFunction(() => /stale read/.test(document.querySelector('.utb-status')?.textContent ?? ''));
      assert.equal(await page.locator('[data-dashboard-copy]').first().isDisabled(), true, 'Stale snapshot must disarm copy controls');
      const unexpected = diagnostics.all().filter(d => !/503|Service Unavailable/.test(d));
      assert.deepEqual(unexpected, []);
    } finally {
      await context.close();
    }
  }

  // 6e: pagehide evicts private history & aborts pending reads; pageshow reauthorizes via fresh=1 before restoring
  resetHandlers();
  {
    const secretAnswer = 'PRIVATE_BFCACHE_TEXT_987';
    answersEnvelope = {
      coverage: 'complete',
      omitted_answers: 0,
      answers: [{
        title: 'Private Q', answer: secretAnswer, answered_at: NOW_SEC - 10,
        state: 'delivered', delivery_status: 'delivered', overdue: false,
      }],
    };
    const { page, context, diagnostics } = await openPage(browser, [1440, 900], false);
    try {
      await assertDashboard(page, pageUrl);
      assert.match(await page.locator('[data-recent-answers]').textContent(), new RegExp(secretAnswer));

      // Suppress the dashboard's visibility-gated periodic reads during the restore.
      await page.evaluate(() => {
        Object.defineProperty(document, 'hidden', { configurable: true, value: true });
        window.dispatchEvent(new PageTransitionEvent('pagehide', { persisted: true }));
      });
      assert.doesNotMatch(await page.locator('body').textContent(), new RegExp(secretAnswer));

      // Hold answers on pageshow restore -> history must stay cleared until fresh admitted answers complete
      const restoreAnswersHeld = Promise.withResolvers();
      const holdRestore = Promise.withResolvers();
      answersHandler = (_url, reply) => {
        holdRestore.promise.then(() => reply());
        restoreAnswersHeld.resolve();
      };
      apiRequests.length = 0;
      // The reauthorizing notice is already present from pagehide.
      await Promise.all([
        page.waitForResponse(response => response.url() === origin + '/api/om?view=board&fresh=1'
          && response.request().method() === 'GET'),
        Promise.race([
          restoreAnswersHeld.promise,
          delay(5000, undefined, { ref: false }).then(() => assert.fail('Restore answers request did not reach the fixture')),
        ]),
        page.evaluate(() => window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }))),
      ]);
      await page.waitForFunction(() => document.querySelector('[data-recent-answers]')?.textContent.includes('Reauthorizing'));
      assert.doesNotMatch(await page.locator('body').textContent(), new RegExp(secretAnswer));
      assert.ok(apiRequests.includes('/api/om?view=board&fresh=1'), 'pageshow restore must request fresh=1');
      answersHandler = null;
      holdRestore.resolve();
      await page.waitForFunction(txt => document.querySelector('[data-recent-answers]')?.textContent.includes(txt), secretAnswer);
      const unexpected = diagnostics.all().filter(d => !/net::ERR_ABORTED/.test(d));
      assert.deepEqual(unexpected, []);
    } finally {
      await context.close();
    }
  }
}

// ---- Scenario 7: Real backend data projections (a11.6 real Python timeline producer + a11.4 real page_reply fitted Board + usage deadline + digest) ----
async function checkDataProjections(browser) {
  resetHandlers();
  const obsId = 'os#801';
  const stateId = 'os#802';
  const mergeId = 'os#803';

  // a11.6: Source chronology directly from the real Python timeline producer
  const producedTimeline = runProducer(`
import types
from om_work import board as ob

day = ${JSON.stringify(DAY)}
now = ${NOW_SEC}
work = [
    {'id': ${JSON.stringify(obsId)}, 'lane': 'now'},
    {'id': ${JSON.stringify(stateId)}, 'lane': 'now'},
    {'id': ${JSON.stringify(mergeId)}, 'lane': 'now'},
]
read_obs = types.SimpleNamespace(status_history=lambda _item: {'events': [
    {'updated_at': day + 'T11:00:00+08:00', 'state': 'working', 'initial': True, 'reason': 'First report'},
]})
read_states = types.SimpleNamespace(status_history=lambda _item: {'events': [
    {'updated_at': day + 'T09:00:00+08:00', 'state': 'blocked', 'initial': False, 'blocker': 'Waiting on edge verify'},
    {'updated_at': day + 'T10:30:00+08:00', 'state': 'idle', 'initial': False, 'reason': 'Between turns'},
    {'updated_at': day + 'T12:00:00+08:00', 'state': 'needs-you', 'initial': False, 'reason': 'Awaiting j3w1'},
]})
raw_tl = {'work': {
    ${JSON.stringify(obsId)}: ob._timeline_entry(ob._report_events(read_obs, {}, None), earlier=False, binding=False),
    ${JSON.stringify(stateId)}: ob._timeline_entry(ob._report_events(read_states, {}, None), earlier=False, binding=False),
    ${JSON.stringify(mergeId)}: ob._timeline_entry(
        [ob._event('pod', 'settled', day + 'T14:00:00+08:00')],
        earlier=False, binding=False,
        assignments=[{
            'assignment': 'a1', 'role': 'review', 'state': 'in-review',
            'dispatched_at': day + 'T10:00:00+08:00', 'accepted_at': day + 'T13:30:00+08:00',
            'active': False, 'decision': 'pass', 'outcome': 'succeeded',
        }],
    ),
}}
print(json.dumps(ob._view_timeline(raw_tl, work, stale=False, observed=now)))
`);

  boardRead = {
    work: [
      { id: obsId, repo: 'os', item: 'First report observation only', stage: 'working', status: 'Working' },
      { id: stateId, repo: 'os', item: 'Blocked, idle and waiting spans', stage: 'idle', status: 'Idle' },
      { id: mergeId, repo: 'os', item: 'Pod merge point', stage: 'working', status: 'Delivered' },
    ],
    agents: [{ node: 'a1', role: 'coordinator', status: 'working' }],
    releases: [],
    steps: [],
    build: [{
      stale: false,
      usage: {
        read_at: FIXTURE_CLOCK.iso,
        providers: [{
          provider: 'claude',
          used_percent: 62,
          resets_at: DAY + 'T15:00:00+08:00', // EXPIRED relative to 16:18 clock!
          read_at: FIXTURE_CLOCK.iso,
          source: 'exact',
          stale: false,
        }],
        gaps: [],
      },
      digest: {
        last_sent_at: DAY + 'T09:00:00+08:00',
        next_at: DAY + 'T21:00:00+08:00',
      },
      timeline: producedTimeline,
    }],
  };
  const { page, context, diagnostics } = await openPage(browser, [1440, 900], false);
  try {
    await assertDashboard(page, pageUrl);
    // Expired usage quota deadline omits the badge instead of showing stale 62%.
    assert.equal(await page.locator('.sub-tabs a[href="/usage"] .cnt').count(), 0, 'Omit the badge when the board count is unavailable');
    // Real digest object formats cleanly
    assert.match(await page.locator('.ver-row').textContent(), /09:00 · next 21:00/);

    // Observation-only first report from real Python producer: point marker, ZERO forged segments, empty duration
    const obsRow = page.locator(`[data-timeline-panel] [data-dashboard-row="${obsId}"]`);
    assert.equal(await obsRow.locator('.tl-seg').count(), 0, 'First report observation must never synthesize a segment');
    assert.equal(await obsRow.locator('.tl-pt[data-point-kind="observation"]').count(), 1);
    assert.equal(await obsRow.locator('.tl-dur').textContent(), '');

    // Real Python producer blocked, idle & needs-you spans: explicit blocked (k-failed), neutral idle (k-idle) & wait (k-waiting), NOT k-working
    const stateRow = page.locator(`[data-timeline-panel] [data-dashboard-row="${stateId}"]`);
    assert.equal(await stateRow.locator('.tl-seg.k-working').count(), 0);
    assert.equal(await stateRow.locator('.tl-seg.k-failed').count(), 1);
    assert.equal(await stateRow.locator('.tl-seg.k-idle').count(), 1);
    assert.equal(await stateRow.locator('.tl-seg.k-waiting').count(), 1);
    assert.equal(await stateRow.locator('.tl-dur').textContent(), '7h 18m');

    // Pod merge rendered as point alongside proved segment with bounded duration (3h 30m, not stretched to 16:18)
    const mergeRow = page.locator(`[data-timeline-panel] [data-dashboard-row="${mergeId}"]`);
    assert.equal(await mergeRow.locator('.tl-seg.k-review').count(), 1);
    assert.equal(await mergeRow.locator('.tl-pt[data-point-kind="merge"]').count(), 1);
    assert.equal(await mergeRow.locator('.tl-dur').textContent(), '3h 30m');

    // Axis ticks positioned from actual time offsets (t0=08:00, t1=16:18 -> 498m; 10:00 = 120/498 = 24.1%)
    const ticks = await page.locator('.tl-axis .tl-tick').evaluateAll(els => els.map(el => ({
      label: el.textContent,
      left: Number(el.dataset.tickLeft),
    })));
    assert.equal(ticks[0].label, '08:00');
    assert.equal(ticks[0].left, 0);
    assert.equal(ticks[1].label, '10:00');
    assert.ok(Math.abs(ticks[1].left - 24.1) < 0.2, '10:00 tick offset must match real axis ratio, got ' + ticks[1].left);

    // a11.4: Real producer-fitted Board (board.page_reply) dropping work rows -> Flow & Queue counts are partial lower bounds, zero != complete
    const fittedBoard = runProducer(`
from om_work import board as ob
view = {
    'work': [
        {'id': f'os#{100 + i}', 'repo': 'os', 'number': 100 + i,
         'title': f'Big work item {i} ' + ('y' * 1800), 'lane': 'later', 'url': '', 'who': 'lead',
         'next': 'Wait ' + ('z' * 1800), 'work_state': 'open'}
        for i in range(120)
    ],
    'agents': [],
    'releases': [],
    'steps': [],
    'build': [{'stale': False, 'gaps': [], 'incomplete': []}],
}
fitted = ob.page_reply(view)
assert any('work omitted to fit' in g for g in fitted['build'][0]['gaps'])
assert any(r['id'].startswith('page-gap:') for r in fitted['work'])
print(json.dumps(fitted))
`);
    boardRead = fittedBoard;
    await assertDashboard(page, pageUrl + '&load=fitted-work');
    const flowPanel = page.locator('section.panel[aria-label="Flow and exceptions"][data-work-partial="1"]');
    assert.equal(await flowPanel.count(), 1, 'Fitted board dropping work rows must mark Flow panel partial');
    assert.match(await flowPanel.locator('.hd-n').first().textContent(), /\+ in 7 days \(partial\)/);
    assert.equal(await flowPanel.locator('[data-flow-partial="1"]').count(), 1);
    // Zero queued and zero paused must show '0+' (lower bound), not plain '0'
    const [queuedBtn, pausedBtn] = await page.locator('[data-qh-toggle]').all();
    assert.equal(await queuedBtn.locator('.fn').textContent(), '0+');
    assert.equal(await pausedBtn.locator('.ln').textContent(), '0+');
    // Opening Queue and holds must NOT say 'Nothing is queued or paused'
    await queuedBtn.click();
    const qh = page.locator('[data-queue-holds]');
    assert.equal(await qh.isVisible(), true);
    assert.equal(await qh.getAttribute('data-work-partial'), '1');
    assert.match(await qh.textContent(), /partial read/i);
    assert.doesNotMatch(await qh.textContent(), /Nothing is queued or paused/);
    // KPI Needs a look with 0+ must NOT claim all-clear 'ok' checkmark
    const lookKpi = page.locator('.kpi-card').nth(2);
    assert.match(await lookKpi.locator('.kpi-val').textContent(), /^0\+/);
    assert.equal(await lookKpi.locator('.kpi-top .sg.t-ok').count(), 0);

    // Exercise both independent fits and the page-gap row that repeats the page notice.
    const fitted = runProducer(String.raw`
import re
sys.path.insert(0, 'tests')
from test_om_board import PageFieldTests, issue

case = PageFieldTests()
try:
    case.setUp()
    case.refresh(github=[issue(n, chr(0x770b) * 200) for n in range(1, 1001)])
    board = case.call({'op': 'board.read', 'part': 'page'})['board']
    omitted = {
        match[1]: int(match[2])
        for gap in board['build'][0]['gaps']
        if (match := re.fullmatch(r'(Board(?: page)?): (\d+) work omitted to fit the reply', gap))
    }
    assert omitted == {'Board': 577, 'Board page': 231}, omitted
    assert any(row['id'].startswith('page-gap:') and
               row['item'] == f"Board page: {omitted['Board page']} work omitted to fit the reply"
               for row in board['work'])
    print(json.dumps({'board': board, 'omitted': sum(omitted.values())}))
finally:
    case.doCleanups()
`);
    boardRead = fitted.board;
    await assertDashboard(page, pageUrl + '&load=dual-fit');
    const omission = new RegExp(`\\b${fitted.omitted} work items omitted\\b`);
    await flowPanel.waitFor();
    assert.match(await flowPanel.locator('[data-flow-partial="1"]').textContent(), omission);
    const queueToggle = page.locator('[data-qh-toggle]').first();
    if (await queueToggle.getAttribute('aria-expanded') !== 'true') await queueToggle.click();
    assert.match(await qh.locator('.dash-notice').textContent(), omission);
    assert.deepEqual(diagnostics.all(), []);

    // These producer gaps can hide waiting work even with complete owner-card coverage.
    for (const [index, gaps] of [
      ['Pod: some objectives may be missing from this Board read'],
      ['Work status reports: unknown'],
      [],
    ].entries()) {
      boardRead = {
        work: [], releases: [], agents: [], steps: [],
        build: [{ stale: false, incomplete: [], gaps,
          needs_you: { coverage: 'complete', cards: [], omitted_cards: 0 } }],
      };
      await assertDashboard(page, pageUrl + '&load=waiting-gaps-' + index);
      const kpi = page.locator('[data-needs-you]');
      const waiting = page.locator('[data-wait-panel]');
      const toggle = page.locator('.utb-inbox');
      await toggle.click();
      const inbox = page.locator('[data-inbox]');
      const count = gaps.length ? '—' : '0';
      assert.equal(await kpi.getAttribute('data-needs-you'), count);
      assert.equal(await kpi.textContent(), count);
      assert.match(await kpi.locator('+ .kpi-sub').textContent(), gaps.length ? /count unknown/i : /Nothing waits on you/);
      assert.equal(await waiting.locator('h2').textContent(), `${count} waiting on j3w1`);
      assert.match(await waiting.locator('[data-wait-empty]').textContent(), gaps.length ? /count unknown/i : /Nothing waits on you/);
      assert.match(await toggle.getAttribute('aria-label'), gaps.length ? /count unknown/i : /nothing open/);
      assert.equal(await inbox.locator('.hd-n').textContent(), count);
      assert.match(await inbox.locator('.inbox-body').textContent(), gaps.length ? /count unknown/i : /Nothing needs you/);
      assert.deepEqual(diagnostics.all(), []);
    }
  } finally {
    await context.close();
  }
}

function buildAlignmentSpecimen() {
  const head = /<head>[\s\S]*?<\/head>/.exec(html)[0].replace('</head>', `<script>${frozenClockScript()}</script></head>`);
  const sprite = /<body>\s*(<svg[\s\S]*?<\/svg>)\s*<div class="vp"/.exec(html)[1];
  const uiJs = /<script src="([^"]+om-ui\.js)">/.exec(html)[1];
  const siteJs = /<script src="([^"]+om-site\.js)">/.exec(html)[1];
  const dashJs = /<script type="module" src="([^"]+om-dashboard\.js)">/.exec(html)[1];
  const frames = allScreens.map(([w]) => {
    const isTouch = touch.some(([tw]) => tw === w);
    return `<figure data-frame="K.${w}"><div class="vp" data-w="${w}"${isTouch ? ' data-touch' : ''} style="width:${w}px"><div class="page"><div class="dash-mount" data-dash-specimen="1"></div></div></div></figure>`;
  }).join('\n');
  return `<!doctype html>\n<html lang="en" data-expect-ready="1">${head}
<body>${sprite}<main id="app">${frames}</main>
<script src="${uiJs}"></script>
<script src="${siteJs}"></script>
<script type="module">
import { buildDashboardModel, renderDashboardMarkup, syncTopBar } from ${JSON.stringify(dashJs)};
await document.fonts.ready;
const csrf = (document.querySelector('meta[name="om-csrf"]') || {}).content || '';
const [boardRes, answersRes] = await Promise.all([
  fetch('/api/om?view=board', { credentials: 'same-origin', cache: 'no-store', headers: { 'X-OM-CSRF': csrf } }),
  fetch('/api/om?view=answers', { credentials: 'same-origin', cache: 'no-store', headers: { 'X-OM-CSRF': csrf } }),
]);
const [boardPayload, answersPayload] = await Promise.all([boardRes.json(), answersRes.json()]);
const model = buildDashboardModel(boardPayload, answersPayload, Date.now());
for (const vp of document.querySelectorAll('#app .vp')) {
  const page = vp.querySelector(':scope > .page');
  const mount = page.querySelector('[data-dash-specimen]');
  const wide = Number(vp.dataset.w) >= 600;
  window.CESite.drawBar(page, { working: model.workingAgents, at: new Date(model.nowMs), inbox: model.inbox });
  syncTopBar(mount, model);
  const markup = renderDashboardMarkup(model, { foldOpen: wide });
  const fragment = window.CESite.nodes(markup.replace(/ style="([^"]*)"/g, ' data-dash-geometry="$1"'));
  for (const node of fragment.querySelectorAll('[data-dash-geometry]')) {
    for (const declaration of node.dataset.dashGeometry.split(';')) {
      const [name, value] = declaration.split(':', 2);
      if (/^(height|width|left|bottom|--gut|--gut-n|grid-template-columns)$/.test(name)) {
        node.style.setProperty(name, value);
      }
    }
    node.removeAttribute('data-dash-geometry');
  }
  mount.replaceChildren(fragment);
}
requestAnimationFrame(() => requestAnimationFrame(() => { document.documentElement.dataset.ready = '1'; }));
</script></body></html>`;
}

// ---- Scenario 8: Guarded nine-size alignment sweep using pinned run-checkers.mjs align ----
async function checkNineSizeAlignment() {
  resetHandlers();
  boardRead = {
    ...baseBoard(),
    steps: [{
      id: 'align-step', title: 'Check alignment across sizes', status: 'open', created: FIXTURE_CLOCK.iso, blocker: '',
      parts: [
        { kind: 'instruction', text: 'Verify alignment.' },
        { kind: 'command', where: 'dev terminal', text: 'omctl help' },
        { kind: 'prompt', to: 'Director tab', text: 'Review alignment.' },
      ],
    }],
  };
  const child = spawn(process.execPath, [
    'tests/ui/run-checkers.mjs', 'align', '--url', origin + '/dashboard/cells?fixture=' + FIXTURE_VERSION,
  ], { cwd: REPO_ROOT, stdio: 'inherit' });
  const code = await new Promise((resolve, reject) => {
    child.once('error', reject);
    child.once('exit', resolve);
  });
  assert.equal(code, 0, 'Nine-size Dashboard alignment sweep');
}

// ---- Scenario 9: Parity surfaces (#817) — fixture data wiring, absent-data live honesty, and action safety ----
async function checkDashboardSurfaces(browser) {
  resetHandlers();
  const { summary, answers, omittedAnswers } = dashboardFixtureReads();
  boardRead = summary;
  stopControl = { available: true, stopped: false };
  answersEnvelope = { coverage: 'complete', omitted_answers: omittedAnswers, answers };

  for (const [screen, hasTouch] of [[[1440, 900], false], [[411, 793], true]]) {
    const { page, context, diagnostics } = await openPage(browser, screen, hasTouch);
    try {
      await assertDashboard(page, pageUrl);

      // 1. Since-you-last-looked strip (09:30 · 3 shipped · 2 failed · 1 question)
      const since = page.locator('[data-since]');
      assert.equal(await since.count(), 1);
      assert.equal(await since.isVisible(), true);
      assert.match(await since.locator('.since-l').textContent(), /09:30/);
      assert.equal(await since.locator('[data-since-item]').count(), 3);
      assert.equal(await since.locator('[data-since-item="shipped"]').getAttribute('href'), '/releases');
      assert.equal(await since.locator('[data-since-item="shipped"] b').textContent(), '3');
      assert.equal(await since.locator('[data-since-item="reviews"]').getAttribute('href'), '/steps#stuck');
      assert.equal(await since.locator('[data-since-item="reviews"] b').textContent(), '2');
      assert.equal(await since.locator('[data-since-item="questions"]').getAttribute('href'), '/steps/716-top-bar-option');
      assert.equal(await since.locator('[data-since-item="questions"] b').textContent(), '1');

      // 2. Flow medians (38m, 2h 50m slowest, 41m, 22m)
      assert.equal(await page.locator('.f-stage .fm').count(), 6);
      assert.equal(await page.locator('.f-stage .fm[data-stage-med="queued"]').textContent(), '38m');
      const slowMed = page.locator('.f-stage .fm[data-stage-med="working"]');
      assert.match(await slowMed.textContent(), /2h 50m\s+slowest/);
      assert.ok((await slowMed.getAttribute('class')).includes('is-slow'));
      assert.equal(await page.locator('.f-stage .fm[data-stage-med="in review"]').textContent(), '41m');
      assert.equal(await page.locator('.f-stage .fm[data-stage-med="delivered"]').textContent(), '22m');
      const medianNote = page.locator('.fm-note');
      assert.equal(await medianNote.isVisible(), true);
      if (hasTouch) {
        assert.equal(await medianNote.evaluate(note => {
          const heading = note.previousElementSibling;
          return note.getBoundingClientRect().top >= heading.getBoundingClientRect().bottom - 1;
        }), true, 'The median explanation belongs on a line below the compact Flow heading');
      }

      // 3. Needs you count (5 · 2 cards · 3 posts) and sparklines on all 4 KPI cards
      assert.equal(await page.locator('.sub-tabs a[href="/system"] .cnt').textContent(), '1');
      assert.equal(await page.locator('.sub-tabs a[href="/previews"] .cnt').textContent(), '0');
      const needsKpi = page.locator('.kpi-card').first();
      assert.equal(await needsKpi.locator('[data-needs-you]').getAttribute('data-needs-you'), '5');
      assert.match(await needsKpi.textContent(), /2 cards · 3 posts/);
      assert.equal(await page.locator('.utb-inbox').getAttribute('data-inbox-count'), '5');
      assert.equal(await page.locator('.kpi-card .spark').count(), 4);
      const sparkLens = await page.locator('.kpi-card .spark').evaluateAll(els => els.map(el => el.querySelectorAll('i').length));
      assert.deepEqual(sparkLens, [7, 7, 7, 7]);

      // 4. 14-day two-colour chart & Shipped today KPI link (D93/D94)
      const shippedKpi = page.locator('.kpi-card').nth(3);
      assert.equal(await shippedKpi.getAttribute('href'), '/releases?today=1');
      assert.match(await shippedKpi.textContent(), /50 in 14 days/);
      assert.match(await shippedKpi.textContent(), /2 awaiting publication/);
      if (!hasTouch) {
        const shippedPanel = page.locator('[data-shipped-panel]');
        assert.match(await shippedPanel.locator('.hd-r').textContent(), /^50 recorded on dev · 7 today · install history incomplete$/);
        await assertReleaseSeriesColours(page, 'shipped14');
        assert.equal(await shippedPanel.locator('details.ship-nums').evaluate(el => el.open), false);
        const series = await shippedPanel.locator('.chart-tbl tbody tr').evaluateAll(rows =>
          rows.map(row => [...row.querySelectorAll('td')].map(cell => cell.textContent.trim())));
        assert.deepEqual(series[0], fixture.dashboard.shipped14.map(day => (day[2] === null ? '—no data' : String(day[2]))));
      }

      // 5. Recent answers · 3 of 322
      const recent = page.locator('[data-recent-answers]');
      assert.match(await recent.locator('summary').textContent(), /Recent answers · 3 of 322/);
      assert.equal(await recent.locator('.ans-row').count(), 3);

      // 6. Needs a look line for #741
      const lookNote = page.locator('.look-note');
      assert.equal(await lookNote.count(), 1);
      assert.match(await lookNote.textContent(), /#741 \(Agent Map parenting\).*failed a test at 16:08 · Coordinator is on it/);
      const row741 = page.locator('[data-timeline-panel] [data-dashboard-row="project-4#741"] .tl-note');
      assert.equal(await row741.textContent(), 'Explain a failed preview · 6');

      const stopBtn = page.getByRole('button', { name: 'Stop agents' });
      assert.equal(await stopBtn.count(), 1);
      assert.equal(await stopBtn.isVisible(), true);
      assert.equal(await stopBtn.isDisabled(), false);
      const before = controlRequests.length;
      let releaseStop;
      confirmStop = new Promise(resolve => { releaseStop = resolve; });
      const resumeBtn = page.getByRole('button', { name: 'Resume agents' });
      try {
        const posted = page.waitForRequest(r => r.url().endsWith('/api/control/stop') && r.method() === 'POST');
        await stopBtn.click();
        assert.equal((await posted).headers()['x-om-csrf'], 'fixture-csrf');
        assert.equal(await stopBtn.isDisabled(), true, 'Stop is disarmed while the controller is replying');
        assert.equal(await resumeBtn.count(), 0, 'Resume waits for a controller-confirmed stop');
      } finally {
        releaseStop();
        confirmStop = null;
      }
      await resumeBtn.waitFor();
      assert.equal(await resumeBtn.isDisabled(), false);
      const resumed = page.waitForResponse(r => r.url().endsWith('/api/control/resume'));
      await resumeBtn.click();
      assert.equal((await resumed).status(), 200);
      await stopBtn.waitFor();
      assert.deepEqual(controlRequests.slice(before), ['/api/control/stop', '/api/control/resume']);

      if (screen[0] === 1440) {
        const tgBtn = page.locator('[data-wait-kind="card"] a.brand-btn[data-identity="telegram"]');
        assert.equal(await tgBtn.count(), 1);
        assert.equal(await tgBtn.isVisible(), true);
        const vis = await tgBtn.evaluate(el => {
          const r = el.getBoundingClientRect();
          const scroller = el.closest('[data-scroll-key="wait-scroll"]').getBoundingClientRect();
          const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
          return {
            inScroller: r.top >= scroller.top - 1 && r.bottom <= scroller.bottom + 1,
            inViewport: r.top >= 0 && r.bottom <= window.innerHeight + 1,
            reachable: Boolean(hit && (hit === el || el.contains(hit))),
          };
        });
        assert.deepEqual(vis, { inScroller: true, inViewport: true, reachable: true }, 'Answer in Telegram must be visible at 1440 without scrolling');
      }

      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), true);
      assert.deepEqual(diagnostics.all(), []);
    } finally {
      await context.close();
    }
  }

  // The stale Workboard disarms its own actions. Only the controller can disarm Stop or Resume.
  {
    const { page, context, diagnostics } = await openPage(browser, [1440, 900], false);
    try {
      boardSnapshot = 'stale';
      boardRead = { ...summary, build: [{ ...summary.build[0], stale: true }] };
      await assertDashboard(page, pageUrl + '&load=stale-surfaces');
      assert.equal(await page.getByRole('button', { name: 'Stop agents' }).isDisabled(), false, 'Stale Workboard leaves confirmed Stop available');
      assert.equal(await page.locator('[data-wait-panel] a.brand-btn[data-identity="telegram"]').count(), 0);
      assert.equal(await page.locator('.utb-inbox').getAttribute('data-inbox-count'), '1', 'Stale snapshot must exclude unverified inbox posts');
      assert.equal(await page.locator('.sub-tabs a[href="/system"] .cnt').count(), 0, 'Stale snapshot must omit System tab count');
      assert.equal(await page.locator('.sub-tabs a[href="/previews"] .cnt').count(), 0, 'Omit the badge when the board count is unavailable');
      assert.deepEqual(diagnostics.all(), []);
      stopControl = { available: false, stopped: false };
      await assertDashboard(page, pageUrl + '&load=stale-stop-unavailable');
      assert.equal(await page.getByRole('button', { name: 'Stop agents' }).isDisabled(), true);
      assert.equal(await page.getByRole('button', { name: 'Resume agents' }).count(), 0);
      stopControl = { available: false, stopped: true };
      await assertDashboard(page, pageUrl + '&load=stale-resume-unavailable');
      assert.equal(await page.getByRole('button', { name: 'Resume agents' }).isDisabled(), true);
      assert.equal(await page.getByRole('button', { name: 'Stop agents' }).count(), 0);

      stopControl = { available: true, stopped: true };
      await assertDashboard(page, pageUrl + '&load=confirmed-then-unavailable');
      const resume = page.getByRole('button', { name: 'Resume agents' });
      assert.equal(await resume.isEnabled(), true);
      stopControl = { available: false, stopped: true };
      const before = controlRequests.length;
      const checked = page.waitForResponse(r => r.url().endsWith('/api/status'));
      await resume.click();
      await checked;
      assert.equal(await resume.isDisabled(), true);
      assert.equal(controlRequests.length, before, 'Resume must recheck the controller before posting');
    } finally {
      await context.close();
    }
  }

  // Absent producer fields preserve honest live behavior (no fabricated strips, medians, sparklines, posts, counts, or Stop)
  resetHandlers();
  {
    const { page, context, diagnostics } = await openPage(browser, [1440, 900], false);
    try {
      await assertDashboard(page, pageUrl + '&load=live-absent');
      assert.equal(await page.locator('[data-since]').count(), 0);
      assert.equal(await page.locator('.f-stage .fm, .fm-note').count(), 0);
      assert.equal(await page.locator('.kpi-card .spark').count(), 1, 'Only real Shipped today series draws a sparkline when kpi_sparks is absent');
      assert.equal(await page.locator('.utb .utb-stop').count(), 0, 'Stop stays absent when stop_control is not declared');
      assert.equal(await page.locator('.sub-tabs a[href="/system"] .cnt').count(), 0, 'System tab omits count when system_count is absent');
      assert.equal(await page.locator('.sub-tabs a[href="/previews"] .cnt').count(), 0, 'Omit the badge when the board count is unavailable');
      assert.equal(await page.locator('[data-needs-you]').getAttribute('data-needs-you'), '0');
      assert.match(await page.locator('[data-recent-answers] summary').textContent(), /0 of 0/);
      assert.deepEqual(diagnostics.all(), []);
    } finally {
      await context.close();
    }
  }

  // Reliable zero vs positive tab counts render honestly on Dashboard
  resetHandlers();
  {
    const { page, context, diagnostics } = await openPage(browser, [1440, 900], false);
    try {
      boardRead = { ...baseBoard(), build: [{ ...baseBoard().build[0], system_count: 0, previews_count: 0 }] };
      await assertDashboard(page, pageUrl + '&load=tab-counts-zero');
      assert.equal(await page.locator('.sub-tabs a[href="/system"] .cnt').textContent(), '0');
      assert.equal(await page.locator('.sub-tabs a[href="/previews"] .cnt').textContent(), '0');
      boardRead = { ...baseBoard(), build: [{ ...baseBoard().build[0], system_count: 2, previews_count: 3 }] };
      await assertDashboard(page, pageUrl + '&load=tab-counts-positive');
      assert.equal(await page.locator('.sub-tabs a[href="/system"] .cnt').textContent(), '2');
      assert.equal(await page.locator('.sub-tabs a[href="/previews"] .cnt').textContent(), '3');
      assert.deepEqual(diagnostics.all(), []);
    } finally {
      await context.close();
    }
  }

  // Live kpi_sparks renders all 4 KPI sparklines when fresh and omits the 3 live series when stale (#853)
  resetHandlers();
  {
    const { page, context, diagnostics } = await openPage(browser, [1440, 900], false);
    try {
      const sparks = { needs_you: [1, 2, 1], moving: [3, 5, 4], needs_look: [0, 1, 2] };
      boardRead = { ...baseBoard(), build: [{ ...baseBoard().build[0], kpi_sparks: sparks }] };
      await assertDashboard(page, pageUrl + '&load=kpi-sparks-fresh');
      assert.equal(await page.locator('.kpi-card .spark').count(), 4);

      boardRead = { ...baseBoard(), build: [{ ...baseBoard().build[0], stale: true, kpi_sparks: sparks }] };
      await assertDashboard(page, pageUrl + '&load=kpi-sparks-stale');
      assert.equal(await page.locator('.kpi-card .spark').count(), 1, 'Stale snapshot must omit live kpi_sparks');
      assert.deepEqual(diagnostics.all(), []);
    } finally {
      await context.close();
    }
  }

  // Live Plan so far posts render in Needs-you with /files/evidence/ href when fresh and hide when stale (#918)
  resetHandlers();
  {
    const { page, context, diagnostics } = await openPage(browser, [1440, 900], false);
    try {
      const posts = [{
        plan: 'Project Analyst',
        title: 'Unify store intake rules',
        age: '15:55',
        href: '/files/evidence/os/analysts/project-plan/PLAN-SO-FAR-v20.md',
      }];
      boardRead = {
        ...baseBoard(),
        build: [{
          ...baseBoard().build[0],
          needs_you: { coverage: 'complete', omitted_cards: 0, cards: [], posts },
        }],
      };
      await assertDashboard(page, pageUrl + '&load=plan-so-far-posts-fresh');
      assert.equal(await page.locator('.utb-inbox').getAttribute('data-inbox-count'), '1');
      await page.locator('.utb [data-inbox-toggle]').click();
      const postLink = page.locator('.utb [data-inbox] a[href="/files/evidence/os/analysts/project-plan/PLAN-SO-FAR-v20.md"]');
      assert.equal(await postLink.count(), 1);
      assert.match(await postLink.textContent(), /Unify store intake rules/);

      boardRead = {
        ...baseBoard(),
        build: [{
          ...baseBoard().build[0],
          stale: true,
          needs_you: { coverage: 'complete', omitted_cards: 0, cards: [], posts },
        }],
      };
      await assertDashboard(page, pageUrl + '&load=plan-so-far-posts-stale');
      assert.equal(await page.locator('.utb-inbox').getAttribute('data-inbox-count'), '0');
      assert.deepEqual(diagnostics.all(), []);
    } finally {
      await context.close();
    }
  }

  // Live stage_medians_7d renders Flow medians when fresh and omits them when stale (#853)
  resetHandlers();
  {
    const { page, context, diagnostics } = await openPage(browser, [1440, 900], false);
    try {
      const medians = { queued: 40, working: 90, 'in review': 35, delivered: 20 };
      boardRead = { ...baseBoard(), build: [{ ...baseBoard().build[0], stage_medians_7d: medians }] };
      await assertDashboard(page, pageUrl + '&load=stage-medians-fresh');
      assert.equal(await page.locator('.f-stage .fm[data-stage-med="queued"]').textContent(), '40m');
      assert.equal(await page.locator('.f-stage .fm[data-stage-med="working"]').textContent(), '1h 30m slowest');
      assert.ok((await page.locator('.f-stage .fm[data-stage-med="working"]').getAttribute('class')).includes('is-slow'));
      assert.equal(await page.locator('.f-stage .fm[data-stage-med="in review"]').textContent(), '35m');
      assert.equal(await page.locator('.f-stage .fm[data-stage-med="delivered"]').textContent(), '20m');
      assert.equal(await page.locator('.fm-note').count(), 1);

      boardRead = { ...baseBoard(), build: [{ ...baseBoard().build[0], stale: true, stage_medians_7d: medians }] };
      await assertDashboard(page, pageUrl + '&load=stage-medians-stale');
      assert.equal(await page.locator('.f-stage .fm, .fm-note').count(), 0);
      assert.deepEqual(diagnostics.all(), []);
    } finally {
      await context.close();
    }
  }

  // Live since_events producer + browser last-visit storage (#853)
  resetHandlers();
  {
    const { page, context, diagnostics } = await openPage(browser, [1440, 900], false);
    try {
      const nowSec = NOW_SEC;
      const events = {
        shipped: [nowSec - 120, nowSec - 600, nowSec - 7200],
        reviews: [nowSec - 180],
        questions: [{ at: nowSec - 90, href: '/steps/750-orca-update' }],
      };
      boardRead = { ...baseBoard(), build: [{ ...baseBoard().build[0], since_events: events }] };

      // First visit: no prior last-looked cookie -> strip stays absent, and browser saves visit timestamp.
      await assertDashboard(page, pageUrl + '&load=since-first-visit');
      assert.equal(await page.locator('[data-since]').count(), 0);
      const savedFirst = await page.evaluate(() => document.cookie);
      assert.match(String(savedFirst || ''), /\bce_workboard_last_looked=\d{13}\b/);

      // Return visit after an earlier baseline: counts only events strictly after last_looked_ms.
      const baselineMs = (nowSec - 1800) * 1000;
      const runWithBaseline = async (suffix, nextBoard) => {
        boardRead = nextBoard;
        const { page: p2, context: c2, diagnostics: d2 } = await openPage(browser, [1440, 900], false);
        try {
          await c2.addCookies([{ name: 'ce_workboard_last_looked', value: String(baselineMs), url: origin }]);
          await assertDashboard(p2, pageUrl + '&load=' + suffix);
          return { p2, c2, d2 };
        } catch (err) {
          await c2.close();
          throw err;
        }
      };

      {
        const { p2, c2, d2 } = await runWithBaseline(
          'since-return-visit',
          { ...baseBoard(), build: [{ ...baseBoard().build[0], since_events: events }] },
        );
        try {
          const since = p2.locator('[data-since]');
          assert.equal(await since.count(), 1);
          assert.equal(await since.locator('[data-since-item="shipped"] b').textContent(), '2');
          assert.equal(await since.locator('[data-since-item="shipped"]').getAttribute('href'), '/releases');
          assert.equal(await since.locator('[data-since-item="reviews"] b').textContent(), '1');
          assert.equal(await since.locator('[data-since-item="reviews"]').getAttribute('href'), '/steps#stuck');
          assert.equal(await since.locator('[data-since-item="questions"] b').textContent(), '1');
          assert.equal(await since.locator('[data-since-item="questions"]').getAttribute('href'), '/steps/750-orca-update');
          assert.deepEqual(d2.all(), []);
        } finally {
          await c2.close();
        }
      }

      // Multiple new questions link to /steps; zero new events hide the strip.
      {
        const { p2, c2, d2 } = await runWithBaseline(
          'since-multi-questions',
          {
            ...baseBoard(),
            build: [{
              ...baseBoard().build[0],
              since_events: {
                shipped: [nowSec - 7200],
                reviews: [],
                questions: [
                  { at: nowSec - 90, href: '/steps/750-orca-update' },
                  { at: nowSec - 60, href: '/steps/751-second' },
                ],
              },
            }],
          },
        );
        try {
          assert.equal(await p2.locator('[data-since] [data-since-item]').count(), 1);
          assert.equal(await p2.locator('[data-since] [data-since-item="questions"] b').textContent(), '2');
          assert.equal(await p2.locator('[data-since] [data-since-item="questions"]').getAttribute('href'), '/steps');
          assert.deepEqual(d2.all(), []);
        } finally {
          await c2.close();
        }
      }

      // Zero new events since baseline hides the strip completely.
      {
        const { p2, c2, d2 } = await runWithBaseline(
          'since-zero-new',
          {
            ...baseBoard(),
            build: [{
              ...baseBoard().build[0],
              since_events: { shipped: [nowSec - 7200], reviews: [], questions: [] },
            }],
          },
        );
        try {
          assert.equal(await p2.locator('[data-since]').count(), 0);
          assert.deepEqual(d2.all(), []);
        } finally {
          await c2.close();
        }
      }

      // Stale snapshot omits the since strip even with a prior visit baseline.
      {
        const { p2, c2, d2 } = await runWithBaseline(
          'since-stale',
          { ...baseBoard(), build: [{ ...baseBoard().build[0], stale: true, since_events: events }] },
        );
        try {
          assert.equal(await p2.locator('[data-since]').count(), 0);
          assert.deepEqual(d2.all(), []);
        } finally {
          await c2.close();
        }
      }
      assert.deepEqual(diagnostics.all(), []);
    } finally {
      await context.close();
    }
  }
}

// ---- Scenario 10: Check the live, unmodified Dashboard in the states of seven index frames. ----
async function checkDashboardStates(browser) {
  const index = JSON.parse(readFileSync(join(FIXTURES_DIR, 'index.json'), 'utf8'));
  const targetFiles = new Set([
    'state-needs-you-open-1440x900.png',
    'state-needs-you-open-750x665.png',
    'state-needs-you-open-411x793.png',
    'state-needs-you-zero-411x793.png',
    'state-needs-you-many-1024x768.png',
    'state-work-nothing-new-1440x900.png',
    'state-work-nothing-new-411x793.png',
  ]);
  const frames = index.frames.filter(f => targetFiles.has(f.file));
  assert.equal(frames.length, 7, 'expected 7 Dashboard state frames');
  const touchWidths = new Set([768, 750, 411, 390]);
    for (const frame of frames) {
      resetHandlers();
      const { summary, answers, omittedAnswers } = dashboardFixtureReads();
      const custom = structuredClone(summary);
      if (frame.state === 'needs-you-zero') {
        if (custom.build?.[0]?.needs_you) {
          custom.build[0].needs_you.cards = [];
          custom.build[0].needs_you.posts = [];
        }
        custom.waiting = [];
        custom.build[0].pod_waits.items = [];
      } else if (frame.state === 'needs-you-many') {
        const baseCard = custom.build?.[0]?.needs_you?.cards?.[0] || custom.waiting?.[0];
        if (baseCard && custom.build?.[0]?.needs_you) {
          custom.build[0].needs_you.cards = Array.from({ length: 25 }, (_, i) => ({
            ...baseCard, id: `card-${i + 1}`, title: `${baseCard.title || 'Decision'} #${i + 1}`,
          }));
        }
      } else if (frame.state === 'work-nothing-new') {
        if (custom.build?.[0]) custom.build[0].since = null;
      }
      boardRead = custom;
      stopControl = { available: true, stopped: false };
      answersEnvelope = { coverage: 'complete', omitted_answers: omittedAnswers, answers };
      const [w, h] = frame.screen;
      const isTouch = touchWidths.has(w);
      const context = await createGuardedContext(browser, origin, {
        viewport: { width: w, height: h }, colorScheme: 'dark', reducedMotion: 'reduce',
        hasTouch: isTouch, isMobile: isTouch, deviceScaleFactor: 1,
      });
      await context.addInitScript(frozenClockScript(FIXTURE_CLOCK));
      const page = await context.newPage();
      const diagnostics = attachPageDiagnostics(page);
      try {
        await page.goto(`${origin}/?fixture=${FIXTURE_VERSION}`, { waitUntil: 'load' });
        await waitForPageReady(page);
        if (frame.state === 'needs-you-zero') {
          const recentSummary = await page.locator('[data-recent-answers] > summary').textContent();
          assert.match(recentSummary, /Recent answers · 3 of 322/);
          assert.doesNotMatch(recentSummary, /settled steps/i);
        }
        if (frame.state.startsWith('needs-you-')) {
          const inboxBtn = page.locator('.utb-inbox').first();
          if (await inboxBtn.count()) await inboxBtn.click();
        }
        const root = page.locator('[data-page-root]').first();
        const waits = root.locator('[data-pod-waits-panel]');
        assert.equal(await waits.getAttribute('data-pod-waits-unavailable'), null);
        assert.equal(await waits.locator('[data-pod-wait-row]').count(), custom.build[0].pod_waits.items.length);
        assert.deepEqual(diagnostics.all(), [], `${frame.file} diagnostics`);
      } finally {
        await context.close();
      }
    }
}

const startedAt = Date.now();
const logPhase = phase => console.error(`[dashboard:${scenario} +${Date.now() - startedAt}ms] ${phase}`);

let browser;
try {
  if (scenario !== 'align') {
    logPhase('launching browser');
    browser = await loadPlaywright().chromium.launch({ executablePath: chromiumExecutable(), headless: true });
    logPhase('browser launched');
  }
  if (scenario === 'row') await checkRowLinks(browser);
  else if (scenario === 'settled-operation') await checkSettledOperation(browser);
  else if (scenario === 'queue-desk') await checkQueue(browser, desk, false);
  else if (scenario === 'queue-touch') await checkQueue(browser, touch, true);
  else if (scenario === 'layout-desk') await checkPageContracts(browser, desk, false);
  else if (scenario === 'layout-touch') await checkPageContracts(browser, touch, true);
  else if (scenario === 'card-rows') await checkCardRows(browser);
  else if (scenario === 'waiting-desk') await checkWaiting(browser, [1440, 900], false);
  else if (scenario === 'waiting-cover') await checkWaiting(browser, [411, 793], true);
  else if (scenario === 'lifecycle') await checkLifecycle(browser);
  else if (scenario === 'data') {
    await checkDataProjections(browser);
    await checkDashboardSurfaces(browser);
  }
  else if (scenario === 'align') await checkNineSizeAlignment();
  else if (scenario === 'states') await checkDashboardStates(browser);
  else assert.fail('Unknown Dashboard scenario: ' + scenario);
} finally {
  logPhase('closing browser');
  await browser?.close();
  logPhase('closing server');
  server.closeAllConnections?.();
  await new Promise(resolve => server.close(resolve));
  logPhase('closed');
}
