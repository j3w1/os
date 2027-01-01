// Guarded Chromium regression runner for Usage slice U (#786; BUILD-FIDELITY §2.7, §2.21, §5, §7).
//
// Subcommands (each runs as an independent unit test in tests/test_browser_ui_usage.py):
//   node tests/ui/usage.mjs behavior             gauges, 2 AGY pools, forecast & boundary, refresh retention, escaping once, identity & D30 colours
//   node tests/ui/usage.mjs cases                quota intervals, provider and history states, measured tokens and API estimates
//   node tests/ui/usage.mjs widths               D13 fluid chart fills card at 1440 and 411, served face, shape glyphs, zero CSP/console errors
//   node tests/ui/usage.mjs slow-paint           blocking head stylesheets, no inline <style>, styled first frame while API is delayed
//   node tests/ui/usage.mjs screens [desk|touch] layout, V1-V4 clipped text & overlapping controls, served face, true I8/I11, and 0.5px alignment across all 9 screens
//   node tests/ui/usage.mjs nav                  real full-document navigation from legacy /agents to renovation /usage
//   node tests/ui/usage.mjs d97                  D97 unit switch, forecast caps, cache row, speed now, model disclosures, ten worktrees
//   node tests/ui/usage.mjs summary <WxH>        rendered usage summary and providers
import { compactFrameProbe, compactTouchLayout } from './compact-layout.mjs';
import { execFileSync } from 'node:child_process';
import { createServer } from 'node:http';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import assert from 'node:assert/strict';
import {
  FIXTURES_DIR, REPO_ROOT, STATIC_DIR,
  assertInformativeTooltips, attachPageDiagnostics, chromiumExecutable, createGuardedContext, frozenClockScript,
  loadPlaywright, requireFixtureOptIn, FIXTURE_CLOCK, FIXTURE_VERSION,
  workTabParityBoard,
} from './harness.mjs';
import { checkPageAlignment } from './live-alignment.mjs';
import { projectBoardFixture, projectNow } from './board-fixture.mjs';

const SCREENS = [[3440, 1440], [2560, 1440], [1920, 1080], [1440, 900], [1024, 768], [768, 1024], [750, 665], [411, 793], [390, 844]];
const TOUCH = new Set([390, 411, 750, 768]);
const MIME = { '.css': 'text/css; charset=utf-8', '.js': 'text/javascript; charset=utf-8', '.svg': 'image/svg+xml', '.woff2': 'font/woff2' };

// Reuse the carried layout-check.mjs V1-V4 + D49 checker unchanged (clipped text, overlapping controls, touch targets).
async function runLayoutV3Check(page, w, h) {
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
    const VPH = Object.fromEntries(SCREENS);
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

function projectHistory759({ dropLastAgy = false } = {}) {
  const code = `
import json, pathlib, sys, tempfile
sys.path.insert(0, ${JSON.stringify(join(REPO_ROOT, 'kit', 'lib'))})
import om_orca_quota as oq
from om_work import projection as proj
doc = json.loads(pathlib.Path(${JSON.stringify(join(REPO_ROOT, 'tests', 'fixtures', 'quota-history-759.json'))}).read_text(encoding='utf-8'))
if ${dropLastAgy ? 'True' : 'False'}:
    for row in doc['samples']:
        if row['hour'] >= '2026-11-25T19':
            row['pools'].pop('agy-gemini', None)
            row['pools'].pop('agy-claude', None)
with tempfile.TemporaryDirectory() as tmp:
    root = pathlib.Path(tmp)
    (root / oq.HISTORY_NAME).write_text(json.dumps(doc), encoding='utf-8')
    now = max(row['sampled_at'] for row in doc['samples']) + 60.0
    daily = oq.read_daily_usage(now=now, state_dir=root, days=7)
    usage = proj.workboard_usage(
        {'ok': True, 'state': 'ok', 'stale': False, 'read_at': now, 'providers': {}, 'pools': {}},
        daily, now, paused_agents=[], soft_drained_agents=[])
print(json.dumps({'now': now, 'usage': usage}))
`;
  return JSON.parse(execFileSync('python3', ['-I', '-c', code], { encoding: 'utf8', maxBuffer: 1 << 24 }));
}

function renderRoutes() {
  const code = `
import json, sys
sys.path.insert(0, ${JSON.stringify(join(REPO_ROOT, 'kit', 'lib'))})
from om_browser_ui import server, web
assets = server.Assets()
usage_name = server.RENOVATION_ROUTES['/usage']
agents_name = server.RENOVATION_ROUTES['/agents']
csp = dict(web.security_headers({'origin': ''}))['Content-Security-Policy']
print(json.dumps({
  'usageHtml': assets.page(usage_name, 'test-csrf', 'owner@example.com').decode('utf-8'),
  'agentsHtml': assets.page(agents_name, 'test-csrf', 'owner@example.com', path='/agents').decode('utf-8'),
  'csp': csp,
  'prefix': assets.prefix,
}))
`;
  return JSON.parse(execFileSync('python3', ['-I', '-c', code], { encoding: 'utf8', maxBuffer: 1 << 24 }));
}

function tokenFixture() {
  // Item 13 reference geometry with synthetic measured counters on the live wire shape.
  const projects = [
    ['os', 547, 56, 65, 58], ['pod', 99, 10, 12, 14], ['theme', 61, 8, 5, 6], ['project-a', 59, 7, 7, 5],
    ['Director', 41, 6, 2, 4], ['demo-client', 36, 5, 2, 5], ['project.example.com', 42, 5, 5, 5], ['demo-intake', 24, 3, 2, 3],
  ];
  return {
    prices_as_of: '2026-12-06',
    api_value: {
      total_usd: 909, left_out_tokens: 1840000,
      providers: [
        { provider: 'claude', usd: 549, tokens: 56740000, unpriced: [{ model: 'claude-unlisted', tokens: 1840000 }] },
        { provider: 'codex', usd: 215, tokens: 21500000 },
        { provider: 'agy', usd: 145, tokens: 42300000, cache_write_unsplit: true },
      ],
    },
    by_project: projects.map(([project, usd, claude, codex, agy]) => ({
      project, usd, claude_tokens: claude * 567400, codex_tokens: codex * 215000, agy_tokens: agy * 423000,
      claude_share_percent: claude, codex_share_percent: codex, agy_share_percent: agy,
    })),
    top_worktrees: [{ worktree: 'os/usage', usd: 212 }],
    idle_projects: ['example.com', 'demo-shop'],
  };
}

function buildFixtureUsage() {
  const fx = JSON.parse(readFileSync(join(FIXTURES_DIR, 'fixtures.json'), 'utf8'));
  const fc = fx.forecast;
  const now = Date.parse('2026-12-03T16:18:00+08:00');
  const future = new Date(now + 4 * 86400e3).toISOString();
  const fresh = new Date(now + 3600e3).toISOString();
  const sessReset = '2026-12-03T19:00:00+08:00';
  return {
    ok: true,
    state: 'ok',
    stale: false,
    read_at: new Date(now).toISOString(),
    issue_ref: '#759 (Usage quota card)',
    providers: [
      {
        provider: 'claude', state: 'ok', available: true, stale: false, source: 'orca-account-list',
        used_percent: 41, resets_at: future, fresh_until: fresh, stop_percent: 90,
        weekly: { used_percent: 41, remaining_percent: 59, resets_at: future, expired: false },
        fable_weekly: { used_percent: 24, remaining_percent: 76, resets_at: future, expired: false },
        forecast: fc.claude,
      },
      {
        provider: 'codex', state: 'ok', available: true, stale: false, source: 'orca-account-list',
        used_percent: 54, resets_at: future, fresh_until: fresh, stop_percent: 92,
        weekly: { used_percent: 54, remaining_percent: 46, resets_at: future, expired: false },
        session: { used_percent: 28, remaining_percent: 72, resets_at: sessReset, expired: false },
        forecast: fc.codex,
      },
      {
        provider: 'antigravity', state: 'ok', available: true, stale: false, source: 'orca',
        fresh_until: fresh,
        pools: {
          'agy-gemini': {
            pool: 'agy-gemini', group: 'Gemini Models', source: 'orca', state: 'ok', available: true, stale: false,
            fresh_until: fresh, weekly: { used_percent: 32, remaining_percent: 68, resets_at: future, expired: false },
            session: { used_percent: 12, remaining_percent: 88, resets_at: sessReset, expired: false },
            paused: false, soft_drained: false, forecast: fc['agy-gemini'],
          },
          'agy-claude': {
            pool: 'agy-claude', group: 'Claude and GPT models', source: 'orca', state: 'ok', available: true, stale: false,
            fresh_until: fresh, weekly: { used_percent: 78, remaining_percent: 22, resets_at: future, expired: false },
            session: null, paused: false, soft_drained: true, forecast: fc['agy-claude'],
          },
        },
      },
    ],
    per_day: fx.dashboard.usage7.map(([label, c, x, a], i) => ({
      label, claude_percent: c, codex_percent: x, antigravity_percent: a, today: i === 6,
    })),
    history: { available: true, stale: false, code: 'ok', sample_count: 14 },
  };
}

// The pinned sample week (Nov 27 to Dec 3) on the live #865 wire shape: measured daily quota percentages,
// 14 China days of tokens, $ estimates and cache-hit ratios, per-model amounts, 15-minute output and ten
// named task worktrees. The page computes shares, forecasts and the summary line itself.
const PARITY_DATES = ['2026-11-27', '2026-11-28', '2026-11-29', '2026-11-30', '2026-12-01', '2026-12-02', '2026-12-03'];

function parityDaily(daily) {
  const byKey = Object.fromEntries(daily.providers.map(provider => [provider.key, provider]));
  const earlier = Array.from({ length: 7 }, (_, i) => new Date(Date.parse('2026-11-20T12:00:00+08:00') + i * 86400e3)
    .toISOString().slice(0, 10));
  const unmeasured = { tokens: null, usd: null, cache_hit_ratio: null, partial: true };
  const cell = (key, index) => {
    const provider = byKey[key === 'agy' ? 'antigravity' : key];
    const tokens = provider?.tokens?.[index];
    if (tokens === null || tokens === undefined) return { ...unmeasured, partial: false };
    const cache = provider.cache?.[index];
    return {
      tokens: Math.round(tokens * 1e6), usd: provider.usd[index],
      cache_hit_ratio: cache === null || cache === undefined ? null : cache / 100, partial: false,
    };
  };
  return [
    ...earlier.map(date => ({ date, partial: true, providers: { claude: unmeasured, codex: unmeasured, agy: unmeasured } })),
    ...PARITY_DATES.map((date, index) => ({
      date, partial: index === PARITY_DATES.length - 1,
      providers: { claude: cell('claude', index), codex: cell('codex', index), agy: cell('agy', index) },
    })),
  ];
}

function buildParityUsage(source = null, { keepForecastRates = false } = {}) {
  const { usage: sample, forecast } = JSON.parse(readFileSync(join(FIXTURES_DIR, 'fixtures.json'), 'utf8'));
  const usage = source || sample;
  const daily = usage.daily || sample.daily;
  const percentages = Object.fromEntries(daily.providers.map(provider => [provider.key, provider.pct]));
  const weekCache = Object.fromEntries(daily.providers.map(provider => [provider.key, provider.cacheWeek]));
  return {
    ...buildFixtureUsage(),
    per_day: daily.days.map((day, index) => ({
      date: PARITY_DATES[index],
      label: day.label,
      claude_percent: percentages.claude[index],
      codex_percent: percentages.codex[index],
      antigravity_percent: percentages.antigravity[index],
      today: day.today === true,
    })),
    daily: parityDaily(daily),
    prices_as_of: usage.prices_as_of,
    api_value: {
      ...usage.api_value,
      providers: usage.api_value.providers.map(row => {
        const provider = row.provider === 'antigravity' ? 'agy' : row.provider;
        const measured = row.usd !== null;
        const tokensPerMinute = forecast[row.provider]?.tpm;
        return {
          provider, usd: row.usd,
          // The mockup gives shares. Synthetic token counts represent those shares on the live wire.
          tokens: measured ? 100 : null,
          unpriced: (row.unpriced || []).map(model => ({ model: model.model, tokens: model.tokens })),
          models: measured ? (row.models || []).map(model => ({ model: model.model, tokens: model.share, usd: model.usd, priced: true })) : [],
          cache: measured ? {
            cache_hit_ratio: weekCache[row.provider] === null || weekCache[row.provider] === undefined ? null : weekCache[row.provider] / 100,
          } : null,
          output_tokens_15m: (measured || keepForecastRates) && Number.isFinite(tokensPerMinute) ? tokensPerMinute * 15 : null,
          ...(provider === 'agy' && row.note ? { cache_write_unsplit: true } : {}),
        };
      }).concat(usage.api_value.providers.some(row => ['agy', 'antigravity'].includes(row.provider)) ? [] : [
        { provider: 'agy', usd: null, tokens: null, unpriced: [], models: [], cache: null, output_tokens_15m: null },
      ]),
    },
    by_project: usage.by_project.map(({ project, ...row }) => ({
      ...row,
      ...(row.kind === 'seat' ? { name: project.toLowerCase() }
        : row.kind === 'unattributed' ? {} : { project }),
      claude_tokens: row.claude_share_percent,
      codex_tokens: row.codex_share_percent,
      agy_share_percent: row.antigravity_share_percent ?? null,
      agy_tokens: row.antigravity_share_percent ?? null,
    })),
    top_worktrees: (usage.top_worktrees || []).map(row => {
      const [, number, title] = /^#(\d+) \((.*)\)$/.exec(row.issue);
      return { worktree: `os/${row.slug}`, usd: row.usd, issue: Number(number), title };
    }),
    worktree_summary: usage.task_stats ? {
      task_count: usage.task_stats.count, priced_task_count: usage.task_stats.count,
      median_usd: usage.task_stats.count ? usage.task_stats.median_usd : null, partial: false,
    } : undefined,
    idle_projects: usage.idle_projects,
  };
}

const fixtureQuery = 'fixture=' + FIXTURE_VERSION;
const fixtureEnv = { OM_UI_V3_FIXTURE_MODE: 'test' };

async function startHarnessServer({ usageResponder, boardUsage = buildFixtureUsage, boardFrame, boardParity = false, delayUsageMs = 0, fixtureOnly = false, withLegacyOm = false } = {}) {
  const real = renderRoutes();
  const fixtures = JSON.parse(readFileSync(join(FIXTURES_DIR, 'fixtures.json'), 'utf8'));
  const agents = Array.from({ length: 8 }, (_, i) => ({ node: 'a' + i, status: 'working' }));
  const needsYou = fixtureOnly ? {
    coverage: 'complete',
    cards: fixtures.needsYou.cards.map(card => ({ kind: 'decision', title: card.title, from: card.plan,
      opened_at: FIXTURE_CLOCK.epochMs / 1000 - 3600 })),
    posts: fixtures.needsYou.posts,
  } : undefined;
  let lastUsage;
  let nowBoard;
  const server = createServer((req, res) => {
    // Don't let route.fetch() reuse a socket the fixture server is about to close.
    res.setHeader('Connection', 'close');
    const u = new URL(req.url, 'http://127.0.0.1');
    if (withLegacyOm && u.pathname === '/agents') {
      res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8', 'Content-Security-Policy': real.csp });
      res.end(real.agentsHtml);
      return;
    }
    if (u.pathname === '/usage') {
      if (fixtureOnly) {
        const gate = requireFixtureOptIn(req.url, fixtureEnv);
        if (!gate.allowed) {
          res.writeHead(gate.status);
          res.end();
          return;
        }
      }
      res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8', 'Content-Security-Policy': real.csp });
      res.end(real.usageHtml);
      return;
    }
    if (u.pathname.startsWith(`${real.prefix}app/`)) {
      const rel = u.pathname.slice(`${real.prefix}app/`.length);
      const file = join(STATIC_DIR, rel);
      const ext = rel.slice(rel.lastIndexOf('.'));
      try {
        const data = readFileSync(file);
        res.writeHead(200, {
          'Content-Type': MIME[ext] || 'application/octet-stream',
          'Cache-Control': 'private, max-age=31536000, immutable',
        });
        res.end(data);
      } catch {
        res.writeHead(404);
        res.end('not found');
      }
      return;
    }
    if (u.pathname === '/api/status' && req.method === 'GET') {
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ ok: true, stop_control: { available: true, stopped: false } }));
      return;
    }
    if (u.pathname === '/api/om' && (u.searchParams.get('view') === 'now' || u.searchParams.get('view') === 'board')) {
      res.writeHead(200, { 'Content-Type': 'application/json' });
      const usage = boardUsage();
      const source = { work: [], steps: [], agents, build: [{ stale: false, needs_you: needsYou, usage }] };
      const isBoard = u.searchParams.get('view') === 'board';
      if (!isBoard) {
        const stamp = JSON.stringify(usage);
        if (nowBoard === undefined || stamp !== lastUsage) {
          nowBoard = projectNow(source, FIXTURE_CLOCK.epochMs / 1000);
          lastUsage = stamp;
        }
      }
      const board = isBoard ? (boardParity ? workTabParityBoard() : source) : nowBoard;
      const send = () => res.end(JSON.stringify({ ok: true, snapshot: 'fresh', board }));
      if (isBoard && boardFrame) {
        // A changing badge distinguishes fresh tabs even when Usage has no badge.
        board.build[0].system_count = boardFrame.tick;
        if (boardFrame.hold) return boardFrame.hold.promise.then(send);
      }
      send();
      return;
    }
    if (withLegacyOm && u.pathname === '/api/om' && u.searchParams.get('view') === 'agents') {
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ ok: true, tab: { agents: [{ node: 'director', role: 'director', status: 'working' }], work: [], build: { stale: false } } }));
      return;
    }
    if (withLegacyOm && u.pathname === '/api/om' && u.searchParams.get('view') === 'answers') {
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ ok: true, answers: [] }));
      return;
    }
    if (withLegacyOm && u.pathname === '/api/om/comms/stream') {
      res.writeHead(200, { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache' });
      res.end(': ok\n\n');
      return;
    }
    if (withLegacyOm && u.pathname === '/api/om' && u.searchParams.get('view') === 'agents') {
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ ok: true, tab: { agents: [] } }));
      return;
    }
    if (withLegacyOm && u.pathname === '/api/om' && u.searchParams.get('view') === 'board') {
      res.writeHead(200, { 'Content-Type': 'application/json' });
      const nowIso = '2026-12-03T16:18:00+08:00';
      res.end(JSON.stringify({
        ok: true,
        at: nowIso,
        board: {
          work: [], agents: [], releases: [], steps: [],
          build: [{ id: 'build', at: nowIso, usage: buildFixtureUsage() }],
        },
      }));
      return;
    }
    if (u.pathname === '/api/om' && u.searchParams.get('view') === 'usage') {
      const send = async () => {
        const out = usageResponder ? await usageResponder(req) : { status: 200, body: { ok: true, tab: { build: { usage: buildFixtureUsage() } } } };
        res.writeHead(out.status || 200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify(out.body));
      };
      if (delayUsageMs > 0) setTimeout(() => { send(); }, delayUsageMs);
      else send();
      return;
    }
    res.writeHead(404);
    res.end('not found');
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address();
  return { server, origin: `http://127.0.0.1:${port}` };
}

async function runBehavior() {
  let usagePayload = { ...buildFixtureUsage(), issue_ref: '#759 (Usage quota card)' };
  let failStatus = 0;
  let failQueue = [];
  let holdGate = null;
  let usageRequests = 0;
  const { server, origin } = await startHarnessServer({
    boardUsage: () => failStatus ? null : usagePayload,
    usageResponder: async () => {
      usageRequests++;
      if (holdGate) {
        const gate = holdGate;
        holdGate = null;
        gate.started.resolve();
        await gate.release.promise;
      }
      if (failQueue.length) {
        const st = failQueue.shift();
        if (st) return { status: st, body: { ok: false } };
      }
      if (failStatus) return { status: failStatus, body: { ok: false } };
      return { status: 200, body: { ok: true, tab: { build: { usage: usagePayload } } } };
    },
  });
  const pw = await loadPlaywright();
  const browser = await pw.chromium.launch({ executablePath: chromiumExecutable(), headless: true });
  try {
    const ctx = await createGuardedContext(browser, origin, { viewport: { width: 1440, height: 900 } });
    const page = await ctx.newPage();
    await page.clock.install({ time: new Date('2026-12-03T16:18:00+08:00') });
    const diag = attachPageDiagnostics(page);
    await page.goto(`${origin}/usage`, { waitUntil: 'networkidle' });
    await page.locator('html[data-ready="1"]').waitFor();
    await page.waitForSelector('[data-usage-loaded="1"]');

    // 1. Both Antigravity pools + Claude + Codex rendered + forecast state + synced Agents tab count
    const text = await page.locator('main.dash').innerText();
    for (const expected of ['Claude', '41%', 'Fable weekly', '24%', 'OpenAI Codex', '54%', '28% of the session', 'Antigravity', '2 pools', 'agy-gemini', '32%', 'routable', 'agy-claude', '78%', 'draining', 'Quota used per day']) {
      assert.ok(text.includes(expected), `missing expected text: ${expected}`);
    }
    const fcCheck = await page.evaluate(() => {
      return {
        gauges: document.querySelectorAll('.gauge-bar[data-fc]').length,
        projections: document.querySelectorAll('.gauge-fc').length,
        warns: document.querySelectorAll('[data-fc-warn]').length,
        notes: document.querySelectorAll('.fc-note').length,
        agentsTabCount: document.querySelector('a.sub-tab[href="/agents"] .cnt')?.textContent?.trim(),
        topLinks: [...document.querySelectorAll('.utb-nav .utb-link')].map(a => [a.textContent.trim(), a.getAttribute('href')]),
        chartHeaderLinks: document.querySelectorAll('[data-usage-chart] .panel-hd a').length,
        chartHeaderText: document.querySelector('[data-usage-chart] .panel-hd .hd-l')?.textContent?.trim() || '',
      };
    });
    assert.equal(fcCheck.gauges, 4, 'expected 4 forecast gauges when forecast supplied');
    assert.equal(fcCheck.projections, 4, 'expected 4 dashed projections');
    assert.equal(fcCheck.warns, 1, 'expected 1 run-out warning (Codex)');
    assert.equal(fcCheck.notes, 1, 'expected forecast note when forecast supplied');
    assert.equal(fcCheck.agentsTabCount, '8', 'Agents tab count must sync with shared top bar working count');
    assert.deepEqual(fcCheck.topLinks, [['Work', '/'], ['Browser', '/browser'], ['Phone', '/phone']], 'top-bar canonical order/links');
    assert.equal(fcCheck.chartHeaderLinks, 0);
    assert.equal(fcCheck.chartHeaderText, 'Quota used per day percentage points · China time');

    // 2. PoD#2 & D30: Proper hex/rgb normalization + computed-style audit (no provider colour leaks outside [data-identity])
    const colourAudit = await page.evaluate(() => {
      const normHex = raw => {
        const s = (raw || '').trim().toLowerCase();
        if (!s || s === 'none' || s === 'transparent') return '';
        const h3 = /^#([0-9a-f])([0-9a-f])([0-9a-f])$/.exec(s);
        if (h3) return `#${h3[1]}${h3[1]}${h3[2]}${h3[2]}${h3[3]}${h3[3]}`;
        const h6 = /^#([0-9a-f]{6})$/.exec(s);
        if (h6) return `#${h6[1]}`;
        const rgb = /^rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)(?:\s*,\s*([\d.]+))?\s*\)$/.exec(s);
        if (!rgb) return '';
        if (rgb[4] !== undefined && parseFloat(rgb[4]) === 0) return '';
        return '#' + [rgb[1], rgb[2], rgb[3]].map(n => Number(n).toString(16).padStart(2, '0')).join('');
      };
      const csRoot = getComputedStyle(document.documentElement);
      const idClaude = normHex(csRoot.getPropertyValue('--id-claude'));
      const idCodex = normHex(csRoot.getPropertyValue('--id-codex'));
      const idAgy = normHex(csRoot.getPropertyValue('--id-antigravity'));
      const leaked = [];
      for (const el of document.querySelectorAll('main.dash *')) {
        if (el.closest('[data-identity]')) continue;
        const cs = getComputedStyle(el);
        for (const prop of ['backgroundColor', 'color', 'fill', 'stroke', 'borderTopColor', 'borderBottomColor']) {
          const c = normHex(cs[prop]);
          if (c && (c === idClaude || c === idAgy)) {
            leaked.push(`${el.tagName}.${el.className} ${prop}=${c}`);
          }
        }
      }
      const gaugeFills = {
        claude: normHex(getComputedStyle(document.querySelector('.gauge-fill[data-identity="claude"]')).backgroundColor),
        codex: normHex(getComputedStyle(document.querySelector('.gauge-fill[data-identity="codex"]')).backgroundColor),
        antigravity: normHex(getComputedStyle(document.querySelector('.gauge-fill[data-identity="antigravity"]')).backgroundColor),
      };
      const chartBars = {
        claude: normHex(getComputedStyle(document.querySelector('.fbar-seg[data-identity="claude"]')).backgroundColor),
        codex: normHex(getComputedStyle(document.querySelector('.fbar-seg[data-identity="codex"]')).backgroundColor),
        antigravity: normHex(getComputedStyle(document.querySelector('.fbar-seg[data-identity="antigravity"]')).backgroundColor),
      };
      const computedChart = {
        axis: normHex(getComputedStyle(document.querySelector('.fchart-plot'), '::after').backgroundColor),
        grid: normHex(getComputedStyle(document.querySelector('.fgrid i')).backgroundColor),
        label: normHex(getComputedStyle(document.querySelector('.fbar-val')).color),
      };
      const rootTokens = {
        idClaude, idCodex, idAgy,
        s1: normHex(csRoot.getPropertyValue('--ch-s1-bg')),
        grid: normHex(csRoot.getPropertyValue('--chart-grid')),
        axis: normHex(csRoot.getPropertyValue('--chart-axis')),
        label: normHex(csRoot.getPropertyValue('--chart-label')),
      };
      const identityCount = document.querySelectorAll('main.dash [data-identity]').length;
      return { leaked, gaugeFills, chartBars, computedChart, rootTokens, identityCount };
    });
    assert.equal(colourAudit.rootTokens.idClaude, '#d97757', 'Claude identity token must normalize');
    assert.equal(colourAudit.rootTokens.idCodex, '#ffffff', 'Codex identity token must normalize');
    assert.equal(colourAudit.rootTokens.idAgy, '#3186ff', 'Antigravity identity token must normalize');
    assert.deepEqual(colourAudit.leaked, [], `provider colours leaked outside [data-identity]: ${colourAudit.leaked}`);
    assert.deepEqual(colourAudit.gaugeFills, { claude: '#d97757', codex: '#ffffff', antigravity: '#3186ff' });
    assert.deepEqual(colourAudit.chartBars, { claude: '#d97757', codex: '#ffffff', antigravity: '#3186ff' });
    assert.equal(colourAudit.computedChart.axis, '#9e231f', 'computed chart axis must match D30 #9e231f');
    assert.equal(colourAudit.computedChart.grid, '#2b0e0d', 'computed chart grid must match D30 #2b0e0d');
    assert.equal(colourAudit.computedChart.label, '#d4868b', 'computed chart label must match D30 #d4868b');
    assert.ok(colourAudit.identityCount >= 9, `expected >=9 [data-identity] elements, got ${colourAudit.identityCount}`);
    assert.equal(colourAudit.rootTokens.s1, '#f73f35');
    assert.equal(colourAudit.rootTokens.grid, '#2b0e0d');
    assert.equal(colourAudit.rootTokens.axis, '#9e231f');
    assert.equal(colourAudit.rootTokens.label, '#d4868b');

    // 3. A projection that rounds to 100% or reaches 100% at reset does not warn.
    const nowMs = Date.parse('2026-12-03T16:18:00+08:00');
    const futureIso = new Date(nowMs + 4 * 86400e3).toISOString();
    const freshIso = new Date(nowMs + 3600e3).toISOString();
    usagePayload = {
      ok: true, state: 'ok', stale: false, read_at: new Date(nowMs).toISOString(),
      providers: [
        {
          provider: 'claude', state: 'ok', available: true, stale: false, source: 'orca-account-list',
          used_percent: 90, resets_at: futureIso, fresh_until: freshIso,
          weekly: { used_percent: 90, remaining_percent: 10, resets_at: futureIso, expired: false },
          // a6 finding 5: Thu 13:00..16:00 88/89/89/90 -> Fri 07:00 (15h) rounds rate to 0.6667 (90 + 0.6667*15 > 100),
          // but server exact decision carries outBefore=false and atReset=100: must not warn.
          forecast: { used: 90, rate: 0.6667, resetIn: 15, reset: 'Fri 07:00', outBefore: false, atReset: 100 },
        },
        {
          provider: 'codex', state: 'ok', available: true, stale: false, source: 'orca-account-list',
          used_percent: 100, resets_at: futureIso, fresh_until: freshIso,
          weekly: { used_percent: 100, remaining_percent: 0, resets_at: futureIso, expired: false },
          // Measured 100% must never show a projected run-out warning or dashed extension.
          forecast: { used: 100, rate: 2.0, resetIn: 10, reset: 'Sun 21:00', outBefore: false, atReset: 100 },
        },
        {
          provider: 'antigravity', state: 'ok', available: true, stale: false, source: 'orca', fresh_until: freshIso,
          pools: {
            // a6 finding 6: flat 41.9% must draw no dashed extension even though the label rounds to 42%.
            'agy-gemini': { pool: 'agy-gemini', group: 'Gemini Models', source: 'orca', state: 'ok', available: true, stale: false, fresh_until: freshIso, weekly: { used_percent: 41.9, remaining_percent: 58.1, resets_at: futureIso, expired: false }, forecast: { used: 41.9, rate: 0, resetIn: 10, reset: 'Thu 08:00', outBefore: false, atReset: 41.9 } },
            // a2 finding 6: tiny positive fractional span (41.9% -> 41.904% over 1h, 1h to reset -> 41.908%) must keep positive CSS width.
            'agy-claude': { pool: 'agy-claude', group: 'Claude', source: 'orca', state: 'ok', available: true, stale: false, fresh_until: freshIso, weekly: { used_percent: 41.904, remaining_percent: 58.096, resets_at: futureIso, expired: false }, forecast: { used: 41.904, rate: 0.004, resetIn: 1, reset: 'Thu 17:00', outBefore: false, atReset: 41.908 } },
          },
        },
      ],
      per_day: [{ date: '2026-12-03', label: 'Thu', claude_percent: 5, codex_percent: 4, antigravity_percent: 3, today: true }],
      history: { available: true, stale: false, code: 'ok', sample_count: 2 },
    };
    await page.clock.fastForward(30_000);
    await page.locator('.gauge-bar[data-fc="claude"][data-fc-to="100"]').waitFor();
    const boundary = await page.evaluate(() => ({
      claudeOut: document.querySelector('[data-provider="claude"] .gauge-fc')?.classList.contains('is-out'),
      claudeWarn: document.querySelectorAll('[data-provider="claude"] [data-fc-warn]').length,
      claudeLine: document.querySelector('[data-fc-line="claude"]')?.textContent || '',
      codexTo: document.querySelector('.gauge-bar[data-fc="codex"]')?.dataset.fcTo,
      codexFcBoxes: document.querySelectorAll('[data-provider="codex"] .gauge-fc').length,
      codexWarn: document.querySelectorAll('[data-provider="codex"] [data-fc-warn]').length,
      agyGemTo: document.querySelector('.gauge-bar[data-fc="agy-gemini"]')?.dataset.fcTo,
      agyGemFcBoxes: document.querySelectorAll('.gauge-bar[data-fc="agy-gemini"] .gauge-fc').length,
      agyGemLine: document.querySelector('[data-fc-line="agy-gemini"]')?.textContent || '',
      agyClaudeTo: document.querySelector('.gauge-bar[data-fc="agy-claude"]')?.dataset.fcTo,
      agyClaudeFcBoxes: document.querySelectorAll('.gauge-bar[data-fc="agy-claude"] .gauge-fc').length,
      agyClaudeFcWidth: document.querySelector('.gauge-bar[data-fc="agy-claude"] .gauge-fc')?.style.width || '',
      agyClaudeLine: document.querySelector('[data-fc-line="agy-claude"]')?.textContent || '',
    }));
    assert.equal(boundary.claudeOut, false, 'exact 100% at reset (outBefore=false) must not mark is-out');
    assert.equal(boundary.claudeWarn, 0, 'exact 100% at reset must not show warn glyph');
    assert.ok(boundary.claudeLine.includes('100% at the reset'), `unexpected exact-reset line: ${boundary.claudeLine}`);
    assert.equal(boundary.codexTo, '100', 'to=100 boundary expected for measured 100%');
    assert.equal(boundary.codexFcBoxes, 0, 'measured 100% must draw no dashed extension');
    assert.equal(boundary.codexWarn, 0, 'measured 100% must not show warn glyph');
    assert.equal(boundary.agyGemTo, '42', 'flat 41.9% label must round independently to 42%');
    assert.equal(boundary.agyGemFcBoxes, 0, 'flat 41.9% must draw no dashed extension');
    assert.ok(boundary.agyGemLine.includes('42% at the reset'), `unexpected flat 41.9% line: ${boundary.agyGemLine}`);
    assert.equal(boundary.agyClaudeTo, '42', 'tiny positive span 41.904% -> 41.908% label must round to 42%');
    assert.equal(boundary.agyClaudeFcBoxes, 1, 'tiny positive span must draw a dashed extension');
    assert.ok(parseFloat(boundary.agyClaudeFcWidth) > 0 && Math.abs(parseFloat(boundary.agyClaudeFcWidth) - 0.004) < 1e-6,
      `tiny positive span must keep positive CSS width around 0.004%: ${boundary.agyClaudeFcWidth}`);
    assert.ok(boundary.agyClaudeLine.includes('42% at the reset'), `unexpected tiny positive span line: ${boundary.agyClaudeLine}`);

    // 4. Never blank on refresh (#745 / D48) + preserve panels while HTTP response is held and on refresh error
    failStatus = 503;
    const requestHeld = Promise.withResolvers();
    const release = Promise.withResolvers();
    holdGate = { started: requestHeld, release };
    await page.clock.fastForward(30_000);
    await requestHeld.promise;
    try {
      assert.equal(await page.locator('[data-usage-updating]').count(), 1);
      assert.equal(await page.locator('[data-usage-gauges] .gauge-card').count(), 3);
      assert.equal(await page.locator('[data-fluid-chart="usage7d"]').count(), 1);
    } finally {
      release.resolve();
    }
    await page.locator('[data-usage-updating]').waitFor({ state: 'detached' });
    assert.equal(await page.locator('[data-usage-gauges] .gauge-card').count(), 3, 'panels must stay rendered after refresh error');
    assert.equal(await page.locator('[data-fluid-chart="usage7d"]').count(), 1, 'chart must stay rendered after refresh error');
    failStatus = 0;

    // 5. Escaping ONCE (<, &, ") drawn as literal text, never HTML elements and never double-escaped + absent rate = no forecast
    const hostile = '<usage-mark> & "quote"';
    usagePayload = {
      ok: true, state: 'ok', stale: false,
      issue_ref: hostile,
      providers: [
        { provider: 'claude', state: 'error', available: false, stale: false, code: hostile },
        { provider: 'codex', state: 'stale', available: false, stale: true, weekly: { used_percent: 60, resets_at: '2026-12-01T00:00:00+08:00', expired: true } },
        {
          provider: 'antigravity', state: 'ok', available: true, stale: false, source: 'agy-usage',
          pools: {
            'agy-gemini': { pool: 'agy-gemini', group: hostile, source: 'agy-usage', state: 'ok', available: true, stale: false, weekly: { used_percent: 15, resets_at: '2026-12-08T00:00:00+08:00', expired: false } },
            'agy-claude': { pool: 'agy-claude', group: 'Claude', source: 'agy-usage', state: 'ok', available: true, stale: false, weekly: { used_percent: 100, resets_at: '2026-12-08T00:00:00+08:00', expired: false } },
          },
        },
      ],
      per_day: [{ label: hostile.slice(0, 16), claude_percent: 5, codex_percent: 3, agy_gemini_percent: 2 }],
      history: { available: true, stale: false, code: 'ok', sample_count: 2 },
    };
    await page.clock.fastForward(30_000);
    await page.getByText(hostile, { exact: false }).first().waitFor();
    const escapeAudit = await page.evaluate(needle => {
      const main = document.querySelector('main.dash');
      return {
        markupCount: main.querySelectorAll('usage-mark').length,
        text: main.textContent || '',
        hasLiteral: (main.textContent || '').includes(needle),
        hasDoubleEscaped: (main.textContent || '').includes('&amp;') || (main.textContent || '').includes('&lt;'),
        fcBars: document.querySelectorAll('.gauge-bar[data-fc]').length,
        fcBoxes: document.querySelectorAll('.gauge-fc').length,
        fcLines: document.querySelectorAll('[data-fc-line]').length,
        fcNotes: document.querySelectorAll('.fc-note').length,
        chartHeaderLinks: document.querySelectorAll('[data-usage-chart] .panel-hd .hd-r a').length,
      };
    }, hostile);
    assert.equal(escapeAudit.markupCount, 0, 'test label was parsed as markup');
    assert.ok(escapeAudit.hasLiteral, 'hostile text not drawn literally once');
    assert.equal(escapeAudit.hasDoubleEscaped, false, 'text was double-escaped');
    assert.equal(escapeAudit.chartHeaderLinks, 0, 'non-#759 hostile issue_ref must never render as a link');
    assert.ok(escapeAudit.text.includes('exhausted'), '100% agy-claude pool must show exhausted');
    assert.ok(escapeAudit.text.includes('Reading is stale'), 'stale codex must show Reading is stale');
    assert.equal(escapeAudit.fcBars, 0);
    assert.equal(escapeAudit.fcBoxes, 0);
    assert.equal(escapeAudit.fcLines, 0);
    assert.equal(escapeAudit.fcNotes, 0);
    assert.ok(usageRequests >= 4, 'expected at least 4 usage reads');

    // 6. Transient 401/403 during controller restart (a4.1): retry once after 5250ms whois cache interval,
    // retaining previous panels while pending and recovering cleanly on 200.
    await page.evaluate(() => {
      const schedule = window.setTimeout;
      window.usageAuthRetriesScheduled = 0;
      window.setTimeout = function (callback, delay, ...args) {
        const timer = schedule.call(this, callback, delay, ...args);
        if (delay === 5250) window.usageAuthRetriesScheduled++;
        return timer;
      };
    });
    const waitForUsageDenial = () => page.waitForResponse(response => response.url() === origin + '/api/om?view=usage'
      && response.request().method() === 'GET' && response.status() === 403);
    failQueue = [403];
    const reqsBeforeTransient = usageRequests;
    await Promise.all([waitForUsageDenial(), page.clock.fastForward(30_000)]);
    await page.waitForFunction(() => document.querySelectorAll('[data-usage-updating="1"]').length === 1);
    await page.waitForFunction(() => window.usageAuthRetriesScheduled === 1);
    await page.clock.fastForward(1_000);
    assert.equal(usageRequests, reqsBeforeTransient + 1, 'must not retry before 5250ms auth pause');
    assert.equal(await page.locator('[data-usage-auth-denied="1"]').count(), 0, 'single 403 must not clear page');
    assert.equal(await page.locator('[data-usage-gauges] .gauge-card').count(), 3, 'previous panels must remain during 5250ms auth retry wait');
    assert.equal(await page.locator('[data-fluid-chart="usage7d"]').count(), 1, 'previous chart must remain during 5250ms auth retry wait');
    await page.clock.fastForward(4_300);
    await page.locator('[data-usage-updating]').waitFor({ state: 'detached' });
    assert.equal(usageRequests, reqsBeforeTransient + 2, 'must retry once after 5250ms auth pause');
    assert.equal(await page.locator('[data-usage-auth-denied="1"]').count(), 0, 'recovered retry must not deny session');
    assert.equal(await page.locator('[data-usage-gauges] .gauge-card').count(), 3, 'recovered panels must stay rendered');

    // 7. Repeated definitive denial (403 -> 5250ms -> 403) clears every trace of previous usage data and stops polling.
    failStatus = 403;
    const requestsBeforeDeny = usageRequests;
    await Promise.all([waitForUsageDenial(), page.clock.fastForward(30_000)]);
    await page.waitForFunction(() => document.querySelectorAll('[data-usage-updating="1"]').length === 1);
    await page.waitForFunction(() => window.usageAuthRetriesScheduled === 2);
    assert.equal(await page.locator('[data-usage-auth-denied="1"]').count(), 0, 'first 403 must wait for confirmation retry');
    assert.equal(await page.locator('[data-usage-gauges] .gauge-card').count(), 3, 'panels must stay visible before confirmation retry');
    await page.clock.fastForward(5_250);
    await page.locator('[data-usage-auth-denied="1"]').waitFor();
    const denied = await page.evaluate(needle => ({
      gauges: document.querySelectorAll('.gauge-card').length,
      charts: document.querySelectorAll('[data-fluid-chart]').length,
      fcNotes: document.querySelectorAll('.fc-note').length,
      loadedAttr: document.querySelector('main.dash')?.hasAttribute('data-usage-loaded'),
      mainText: document.querySelector('main.dash')?.textContent || '',
      hasOldHostile: (document.querySelector('main.dash')?.textContent || '').includes(needle),
      usageTabCount: document.querySelector('a.sub-tab[href="/usage"] .cnt')?.textContent?.trim(),
      hasReloadBtn: Boolean(document.querySelector('[data-usage-auth-denied="1"] button')),
    }), hostile);
    assert.equal(denied.gauges, 0, 'repeated 403 session end must clear all gauge cards');
    assert.equal(denied.charts, 0, 'repeated 403 session end must clear the daily chart');
    assert.equal(denied.fcNotes, 0, 'repeated 403 session end must clear forecast notes');
    assert.equal(denied.loadedAttr, false, 'repeated 403 session end must clear data-usage-loaded');
    assert.equal(denied.hasOldHostile, false, 'repeated 403 session end must leave no previous usage data');
    assert.ok(!denied.mainText.includes('agy-gemini') && !denied.mainText.includes('exhausted'), 'previous pool data must be cleared');
    assert.equal(denied.usageTabCount, undefined, 'Usage tab count must reset on session end');
    assert.equal(denied.hasReloadBtn, true, 'session-ended panel must provide a reload button');
    assert.equal(usageRequests, requestsBeforeDeny + 2, 'expected initial 403 plus one confirmation retry after 5250ms');
    await page.clock.fastForward(30_000);
    assert.equal(usageRequests, requestsBeforeDeny + 2, 'polling must stop once session end is definitive');

    assert.deepEqual(diag.pageErrors, [], `pageErrors: ${diag.pageErrors}`);
    const unexpectedConsole = diag.consoleErrors.filter(e => !/status of (503|403|401)/.test(e));
    assert.deepEqual(unexpectedConsole, [], `consoleErrors: ${unexpectedConsole}`);
    const lifecyclePage = await ctx.newPage();
    await lifecyclePage.addInitScript(() => {
      const fetchPage = window.fetch;
      const reads = window.barReads = [];
      window.fetch = (url, options) => {
        if (url !== '/api/status' && url !== '/api/om?view=now') return fetchPage(url, options);
        reads.push({ url, signal: options.signal });
        return new Promise((resolve, reject) => {
          options.signal.addEventListener('abort', () => reject(options.signal.reason), { once: true });
        });
      };
    });
    await lifecyclePage.goto(`${origin}/usage`, { waitUntil: 'domcontentloaded' });
    await lifecyclePage.waitForFunction(() => window.barReads.length === 2);
    const lifecycle = await lifecyclePage.evaluate(() => {
      const snapshot = reads => reads.map(({ url, signal }) => [url, signal.aborted]);
      window.dispatchEvent(new PageTransitionEvent('pagehide', { persisted: true }));
      const onHide = snapshot(window.barReads);
      window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }));
      window.CESite.dispose(document.querySelector('[data-page-root]'));
      return { onHide, onDispose: snapshot(window.barReads.slice(onHide.length)) };
    });
    const cancelledBarReads = [['/api/om?view=now', true], ['/api/status', true]];
    assert.deepEqual(lifecycle.onHide, cancelledBarReads);
    assert.deepEqual(lifecycle.onDispose, cancelledBarReads);
    await ctx.close();
  } finally {
    await browser.close();
    server.closeAllConnections?.();
    server.close();
  }
}

async function runCases() {
  // Preserves all observed legacy test_om_ui.py cases: zero vs unavailable chart intervals,
  // future_reading rejection, live-expired window, session exhausted/unknown, native agy-usage,
  // paused/draining pools and stale/invalid history, with separate token accounting.
  const now = Date.parse('2026-12-03T16:18:00+08:00');
  const futureReset = new Date(now + 5 * 86400e3).toISOString();
  const pastReset = new Date(now - 3600e3).toISOString();
  const futureSess = new Date(now + 2 * 3600e3).toISOString();
  const fresh = new Date(now + 3600e3).toISOString();

  let payload = {
    ok: true, state: 'ok', stale: false, read_at: new Date(now).toISOString(),
    ...tokenFixture(),
    providers: [
      {
        provider: 'claude', source: 'orca-account-list', state: 'stale', available: false, stale: true,
        code: 'future_reading', used_percent: null,
        weekly: { used_percent: 42, remaining_percent: 58, resets_at: futureReset, expired: false },
      },
      {
        provider: 'codex', source: 'orca-account-list', state: 'ok', available: true, stale: false,
        used_percent: 19, fresh_until: fresh,
        weekly: { used_percent: 19, remaining_percent: 81, resets_at: pastReset, expired: false },
      },
      {
        provider: 'antigravity', source: 'agy-usage', state: 'ok', available: true, stale: false,
        fresh_until: fresh,
        pools: {
          'agy-gemini': {
            pool: 'agy-gemini', group: 'Gemini Models', source: 'agy-usage', state: 'ok', available: true, stale: false,
            fresh_until: fresh,
            weekly: { used_percent: 24, remaining_percent: 76, resets_at: futureReset, expired: false },
            session: { used_percent: 100, remaining_percent: 0, resets_at: futureSess, expired: false },
          },
          'agy-claude': {
            pool: 'agy-claude', group: 'Claude and GPT models', source: 'agy-usage', state: 'ok', available: true, stale: false,
            fresh_until: fresh,
            weekly: { used_percent: 40, resets_at: null, expired: false },
            session: null, paused: true,
          },
        },
      },
    ],
    per_day: [
      { date: '2026-12-02', label: 'Wed', claude_percent: 0, codex_percent: null, agy_gemini_percent: 6, agy_claude_percent: 10 },
      { date: '2026-12-03', label: 'Thu', claude_percent: 5, codex_percent: 4, agy_gemini_percent: 0, agy_claude_percent: null, partial: true },
    ],
    history: { available: true, stale: false, code: 'ok', sample_count: 6 },
    gaps: ['Daily quota chart: overnight cross-midnight steps are omitted rather than guessed'],
  };

  const boardFrame = { tick: 0 };
  const { server, origin } = await startHarnessServer({
    boardFrame,
    boardUsage: () => payload,
    usageResponder: () => ({ status: 200, body: { ok: true, tab: { build: { usage: payload } } } }),
  });
  const pw = await loadPlaywright();
  const browser = await pw.chromium.launch({ executablePath: chromiumExecutable(), headless: true });
  let diag;
  const pending = new Set();
  try {
    const originViolations = [];
    const ctx = await createGuardedContext(browser, origin, { viewport: { width: 1440, height: 900 } }, {
      onViolation: message => originViolations.push(message),
    });
    const page = await ctx.newPage();
    await page.clock.install({ time: new Date(now) });
    diag = attachPageDiagnostics(page, { originViolations });
    await page.goto(`${origin}/usage`, { waitUntil: 'networkidle' });
    await page.locator('html[data-ready="1"]').waitFor();
    await page.waitForSelector('[data-usage-loaded="1"]');

    const idleBar = page.locator('.utb-status:not([aria-busy="true"])');
    const finished = async path => {
      pending.add(path);
      await page.waitForEvent('requestfinished', req => req.url() === origin + path);
      pending.delete(path);
    };
    const refresh = async ({ delayBoard = false } = {}) => {
      boardFrame.tick++;
      boardFrame.hold = delayBoard ? Promise.withResolvers() : null;
      // Arm all four reads before the tick. The bar can go idle before the
      // board body arrives, and receiving the body can precede patching the tabs.
      await Promise.all([
        finished('/api/om?view=usage'),
        finished('/api/om?view=board'),
        finished('/api/status'),
        finished('/api/om?view=now').then(async () => {
          if (delayBoard) {
            await idleBar.waitFor();
            boardFrame.hold.resolve();
          }
        }),
        page.clock.fastForward(30_000),
      ]);
      await page.locator('a.sub-tab[href="/system"]').getByText(String(boardFrame.tick), { exact: true })
        .waitFor({ state: 'attached' });
    };
    const state1 = await page.evaluate(() => {
      const main = document.querySelector('main.dash');
      const text = main.innerText;
      const zeroBars = document.querySelectorAll('.fbar-one[data-interval="zero"]').length;
      const unavailBars = document.querySelectorAll('.fbar-one[data-interval="unavailable"]').length;
      const zeroCells = [...document.querySelectorAll('.uch-tbl td[data-interval="zero"]')].map(td => td.textContent.trim());
      const unavailCells = [...document.querySelectorAll('.uch-tbl td[data-interval="unavailable"]')].map(td => td.textContent.trim());
      const tips = [...document.querySelectorAll('.fbar-col')].map(c => c.dataset.tip || '');
      const gaps = document.querySelector('[data-usage-gaps]')?.textContent || '';
      return { text, zeroBars, unavailBars, zeroCells, unavailCells, tips, gaps };
    });
    assert.ok(state1.text.includes('Future-dated reading rejected'), 'future_reading must be rejected');
    assert.ok(state1.text.includes('weekly window expired'), 'live-expired resets_at <= now must be rejected even when expired:false');
    assert.ok(state1.text.includes('session exhausted'), '100% agy-gemini session must show session exhausted');
    assert.ok(state1.text.includes('paused'), 'paused agy-claude pool must show paused');
    assert.match(await page.locator('[data-pool="agy-claude"]').innerText(), /40%/, 'native usage stays visible with an unknown reset');
    assert.ok(state1.text.includes('reset time not reported'), 'an unknown reset is named without guessing');
    assert.ok(state1.text.includes('AGY Gemini') && state1.text.includes('AGY Claude'), 'both AGY pool series must appear in split chart');
    assert.equal(state1.zeroBars, 2, 'expected 2 zero-value chart bars');
    assert.equal(state1.unavailBars, 2, 'expected 2 unavailable chart bars');
    assert.deepEqual(state1.zeroCells, ['0 pp', '0 pp'], 'zero intervals must render 0');
    assert.deepEqual(state1.unavailCells, ['\u2014', '\u2014'], 'unavailable intervals must render em-dash, never 0');
    assert.ok(state1.tips.some(t => t.includes('Claude 0 pp') && t.includes('Codex unavailable')), `unexpected tips: ${state1.tips}`);
    assert.ok(!state1.tips.some(t => t.includes('null pp')), 'tips must never show null pp');
    assert.ok(state1.gaps.includes('cross-midnight'), 'gap note must render');
    const prices = page.locator('[data-api-value]');
    assert.match(await prices.innerText(), /≈ \$909\s+this week/);
    assert.match(await prices.innerText(), /1\.84 M tokens left out: no list price/);
    assert.match(await prices.innerText(), /claude-unlisted\s+no list price/);
    assert.match(await page.locator('[data-api-provider="agy"]').innerText(), /Antigravity\s+≈ \$145/);
    assert.equal(await page.locator('[data-api-provider="agy"]').getAttribute('data-tip'), '42,300,000 tokens measured');
    assert.equal(await page.locator('[data-by-project] .pj-b[data-identity="claude"]').first().getAttribute('data-tip'),
      'Claude · 31,774,400 tokens measured');
    assert.deepEqual(await page.locator('[data-by-project] .pj-h').evaluate(row => [...row.children].map(c => c.textContent)),
      ['project', '$ ≈', 'Claude', 'Codex', 'Antigravity']);
    const firstAgyProject = page.locator('[data-by-project] .pj-row:not(.pj-h) > .pj-b[data-token-provider="agy"]').first();
    assert.equal(await firstAgyProject.locator('.pj-p').innerText(), '58%');
    assert.equal(await firstAgyProject.locator('.pj-t i').evaluate(fill => fill.style.width), '58%');
    assert.equal(await firstAgyProject.getAttribute('data-tip'), 'Antigravity · 24,534,000 tokens measured');
    assert.equal(await page.locator('[data-api-value] [title], [data-by-project] [title], [data-top-worktrees] [title]').count(), 0);
    assert.equal(await firstAgyProject.getAttribute('aria-label'),
      'Antigravity · 24,534,000 tokens measured · 58%');
    assert.equal(await page.locator('[data-by-project] .pj-row').first().evaluate(el => el.style.gridTemplateColumns), '');
    assert.equal(await page.locator('[data-by-project] [data-agy-not-measured]').count(), 0);
    assert.match(await page.locator('[data-top-worktrees]').innerText(), /os\/usage\s+≈ \$212/);
    const estimates = page.locator('[data-by-project] [data-row-kind="project"] .pj-usd, [data-top-worktrees] .wt-cost-usd');
    assert.equal(await estimates.count(), 9);
    assert.deepEqual(
      await page.locator('[data-by-project] [data-row-kind="seat"] .pj-n > :first-child').allTextContents(),
      ['Analysts', 'Leads', 'Director'],
    );
    for (const estimate of await estimates.all()) {
      assert.match(await estimate.innerText(), /^≈ \$[\d,]+$/);
      const mark = estimate.getByRole('img', { name: 'estimate at API list prices' });
      assert.equal(await mark.getAttribute('data-tip'), 'estimate at API list prices');
    }
    const basisText = await page.locator('#usage-api-estimate-basis').innerText();
    assert.equal(basisText, 'Estimates use measured tokens and pinned API list prices; they are not billing totals.');
    assert.doesNotMatch(basisText, /nothing extra is billed/i);
    // The published cache-write indication puts its note under the Antigravity row (no model rows to open here).
    assert.deepEqual(await page.locator('[data-api-value] [data-api-prov-note]').evaluateAll(notes => notes.map(n => ({
      text: n.textContent, after: n.previousElementSibling?.dataset.apiProvider ?? null,
    }))), [{ text: 'Cache writes are not split out by Antigravity; counted at standard input rates.', after: 'agy' }]);

    // Case 1b: genuine absent agy state alongside measured Claude and Codex must mark agy not measured in both panels.
    payload = {
      ...payload,
      prices_as_of: '2026-12-06',
      api_value: {
        total_usd: 764, left_out_tokens: 0,
        providers: [
          { provider: 'claude', usd: 549, tokens: 56740000, partial: false, unpriced: [] },
          { provider: 'codex', usd: 215, tokens: 21500000, partial: false, unpriced: [] },
          { provider: 'agy', usd: null, tokens: null, partial: false, unpriced: [] },
        ],
      },
      by_project: [{
        project: 'os', usd: 764,
        claude_tokens: 56740000, codex_tokens: 21500000, agy_tokens: null,
        claude_share_percent: 100, codex_share_percent: 100, agy_share_percent: null,
      }],
      top_worktrees: [],
      idle_projects: [],
    };
    await refresh();
    await page.locator('[data-by-project] [data-agy-not-measured]').waitFor();
    await idleBar.waitFor();
    assert.match(await page.locator('[data-api-provider="agy"]').innerText(), /Antigravity\s+not measured\s+no token records/);
    const absentAgyProject = page.locator('[data-by-project] .pj-row:not(.pj-h) > .pj-b[data-token-provider="agy"]').first();
    assert.equal(await absentAgyProject.locator('.pj-p').innerText(), '\u2014');
    assert.equal(await absentAgyProject.locator('.pj-t i').count(), 0);
    assert.equal(await absentAgyProject.getAttribute('data-tip'), 'Antigravity · not measured');
    assert.equal(await absentAgyProject.getAttribute('aria-label'), 'Antigravity · not measured');
    assert.match(await page.locator('[data-by-project] [data-agy-not-measured]').innerText(), /agy: not measured · no token records/);
    assert.doesNotMatch(await page.locator('#usage-api-estimate-basis').innerText(), /cache writes/);
    assert.equal(await page.locator('[data-api-value] [data-api-prov-note]').count(), 0);

    // Case 2: expired session -> session unknown, stale history message
    payload = {
      ok: true, state: 'ok', stale: false, read_at: new Date(now).toISOString(),
      providers: [
        {
          provider: 'antigravity', source: 'agy-usage', state: 'ok', available: true, stale: false, fresh_until: fresh,
          pools: {
            'agy-gemini': {
              pool: 'agy-gemini', group: 'Gemini Models', source: 'agy-usage', state: 'ok', available: true, stale: false, fresh_until: fresh,
              weekly: { used_percent: 24, remaining_percent: 76, resets_at: futureReset, expired: false },
              session: { used_percent: 67, remaining_percent: 33, resets_at: pastReset, expired: false },
            },
            'agy-claude': {
              pool: 'agy-claude', group: 'Claude', source: 'agy-usage', state: 'stale', available: false, stale: true, code: 'stale',
              weekly: { used_percent: 15, remaining_percent: 85, resets_at: futureReset, expired: false },
            },
          },
        },
      ],
      per_day: [], prices_as_of: '2026-12-06',
      api_value: { total_usd: 764, partial: true, providers: [{ provider: 'claude', usd: 549, partial: true }] },
      history: { available: false, stale: true, code: 'history_stale', sample_count: 0 },
    };
    await refresh();
    await page.getByText('session unknown', { exact: false }).waitFor();
    await idleBar.waitFor();
    const state2 = await page.locator('main.dash').innerText();
    assert.ok(state2.includes('Daily quota history is stale'), 'stale history message missing');
    assert.match(await prices.innerText(), /not measured\s+reading incomplete/);
    assert.match(await page.locator('[data-by-project-empty]').innerText(), /could only be read in part/);
    assert.equal(await page.locator('[data-by-project] [data-agy-not-measured]').count(), 0);
    assert.doesNotMatch(await prices.innerText(), /\$/, 'prices without measured counts must not render');

    // Case 3: invalid history message
    payload = {
      ok: true, state: 'ok', stale: false, read_at: new Date(now).toISOString(),
      providers: [], per_day: [],
      history: { available: false, stale: false, code: 'invalid', sample_count: 0 },
    };
    await refresh();
    await page.getByText('Daily quota history is unavailable', { exact: false }).waitFor();
    await idleBar.waitFor();

    // Case 4 (#815): active pause/drain hold details, precedence, expiry, unknown reset, and escaping
    const holdNow = now + 120_000;
    const holdFuture = new Date(holdNow + 90 * 60_000).toISOString();
    const holdPast = new Date(holdNow - 30 * 60_000).toISOString();
    const holdHostile = 'agy 5-hour <hold> & "empty"';
    payload = {
      ok: true, state: 'ok', stale: false, read_at: new Date(holdNow).toISOString(),
      providers: [
        {
          provider: 'antigravity', source: 'agy-usage', state: 'ok', available: true, stale: false,
          fresh_until: new Date(holdNow + 3600e3).toISOString(),
          pools: {
            'agy-gemini': {
              pool: 'agy-gemini', group: 'Gemini Models', source: 'agy-usage', state: 'ok', available: true, stale: false,
              fresh_until: new Date(holdNow + 3600e3).toISOString(),
              paused: true, soft_drained: false,
              holds: [
                { state: 'bogus', scope: 'pool', target: 'agy-gemini', owner: 'ce-quota', reason: 'ignored', until: holdFuture },
                { state: 'paused', scope: 'pool', target: 'agy-gemini', owner: 'ce-quota', reason: holdHostile, until: holdFuture },
              ],
              weekly: { used_percent: 30, remaining_percent: 70, resets_at: futureReset, expired: false },
              session: { used_percent: 100, remaining_percent: 0, resets_at: holdFuture, expired: false },
            },
            'agy-claude': {
              pool: 'agy-claude', group: 'Claude and GPT models', source: 'agy-usage', state: 'ok', available: true, stale: false,
              fresh_until: new Date(holdNow + 3600e3).toISOString(),
              paused: true, soft_drained: false,
              holds: [
                { state: 'paused', scope: 'pool', target: 'agy-claude', owner: 'ce-quota', reason: 'agy 5-hour window empty', until: null },
              ],
              weekly: { used_percent: 20, remaining_percent: 80, resets_at: null, expired: false },
              session: { used_percent: 100, remaining_percent: 0, resets_at: null, expired: false },
            },
          },
        },
      ],
      per_day: [],
      history: { available: false, stale: false, code: 'empty', sample_count: 0 },
    };
    await refresh();
    await page.locator('[data-pool-hold="agy-gemini"]').waitFor();
    await idleBar.waitFor();
    const hold1 = await page.evaluate(() => ({
      geminiHead: document.querySelector('[data-pool="agy-gemini"]')?.textContent || '',
      geminiHold: document.querySelector('[data-pool-hold="agy-gemini"]')?.textContent || '',
      claudeHead: document.querySelector('[data-pool="agy-claude"]')?.textContent || '',
      claudeHold: document.querySelector('[data-pool-hold="agy-claude"]')?.textContent || '',
      cardText: document.querySelector('[data-provider="antigravity"]')?.textContent || '',
      bogusTagCount: document.querySelectorAll('hold').length,
    }));
    assert.ok(hold1.geminiHead.includes('paused'), `expected paused on agy-gemini: ${hold1.geminiHead}`);
    assert.ok(hold1.geminiHold.includes(`Paused: ${holdHostile} \u00b7 until `) && hold1.geminiHold.includes('in 1h 30m.'), `unexpected gemini hold: ${hold1.geminiHold}`);
    assert.equal(hold1.bogusTagCount, 0, 'hold reason must be escaped as text');
    assert.ok(hold1.claudeHead.includes('20%') && hold1.claudeHead.includes('paused'), `expected 20% paused on agy-claude: ${hold1.claudeHead}`);
    assert.equal(hold1.claudeHold, 'Paused: agy 5-hour window empty \u00b7 until cleared.');
    assert.ok(hold1.cardText.includes('reset time not reported'), 'unknown reset on agy-claude must be named without guessing');

    // Expired hold on agy-gemini must drop paused status and hold row even when paused:true remains set.
    payload.providers[0].pools['agy-gemini'].holds = [
      { state: 'paused', scope: 'pool', target: 'agy-gemini', owner: 'ce-quota', reason: 'agy 5-hour window empty', until: holdPast },
    ];
    payload.providers[0].pools['agy-gemini'].session = { used_percent: 10, remaining_percent: 90, resets_at: holdFuture, expired: false };
    await refresh();
    await page.locator('[data-pool-hold="agy-gemini"]').waitFor({ state: 'detached' });
    await idleBar.waitFor();
    const hold2 = await page.evaluate(() => ({
      geminiHead: document.querySelector('[data-pool="agy-gemini"]')?.textContent || '',
      geminiHoldCount: document.querySelectorAll('[data-pool-hold="agy-gemini"]').length,
      claudeHoldCount: document.querySelectorAll('[data-pool-hold="agy-claude"]').length,
    }));
    assert.ok(hold2.geminiHead.includes('routable'), `expired hold must return to routable: ${hold2.geminiHead}`);
    assert.equal(hold2.geminiHoldCount, 0, 'expired hold must not render hold row');
    assert.equal(hold2.claudeHoldCount, 1, 'unrelated pool hold must remain visible');

    // Precedence: expired paused hold followed by active soft_drained hold renders draining + maintenance.
    payload.providers[0].pools['agy-gemini'].holds.push({
      state: 'soft_drained', scope: 'provider', target: 'antigravity', reason: 'maintenance', until: null,
    });
    await refresh();
    await page.locator('[data-pool-hold="agy-gemini"]').waitFor();
    await idleBar.waitFor();
    const hold3 = await page.evaluate(() => ({
      geminiHead: document.querySelector('[data-pool="agy-gemini"]')?.textContent || '',
      geminiHold: document.querySelector('[data-pool-hold="agy-gemini"]')?.textContent || '',
    }));
    assert.ok(hold3.geminiHead.includes('draining') && !hold3.geminiHead.includes('routable'), `expected draining on agy-gemini: ${hold3.geminiHead}`);
    assert.equal(hold3.geminiHold, 'Draining: maintenance \u00b7 until cleared.');

    // Case 5 (a4.4): status and Usage tab share the card's expired-week and freshness guard (never fall back to old used_percent).
    const guardNow = holdNow + 90_000;
    payload = {
      ok: true, state: 'ok', stale: false, read_at: new Date(guardNow).toISOString(),
      providers: [
        {
          provider: 'claude', source: 'orca-account-list', state: 'ok', available: true, stale: false,
          used_percent: 41, fresh_until: new Date(guardNow + 3600e3).toISOString(),
          weekly: { used_percent: 41, remaining_percent: 59, resets_at: new Date(guardNow - 60_000).toISOString(), expired: false },
        },
      ],
      per_day: [],
      history: { available: false, stale: false, code: 'empty', sample_count: 0 },
    };
    // Reproduce the top bar going idle before the tab response arrives.
    await refresh({ delayBoard: true });
    await page.getByText('weekly window expired', { exact: false }).waitFor();
    await idleBar.waitFor();
    const guardExpired = await page.evaluate(() => ({
      cardText: document.querySelector('[data-provider="claude"]')?.textContent || '',
      tabCount: document.querySelector('a.sub-tab[href="/usage"] .cnt')?.textContent?.trim(),
      statusText: document.querySelector('.utb-status')?.textContent?.trim() || '',
    }));
    assert.ok(guardExpired.cardText.includes('weekly window expired') && !guardExpired.cardText.includes('41%'), `card must reject expired weekly: ${guardExpired.cardText}`);
    assert.equal(guardExpired.tabCount, undefined, 'Usage tab badge must not fall back to old used_percent when weekly expired');
    assert.ok(guardExpired.statusText.includes('usage unavailable') && !guardExpired.statusText.includes('41%'), `top bar status must share expired-week guard: ${guardExpired.statusText}`);

    // Freshness expired (fresh_until <= now) with future weekly reset must also clear card, tab, and status.
    payload.providers[0].fresh_until = new Date(guardNow - 10_000).toISOString();
    payload.providers[0].weekly.resets_at = new Date(guardNow + 4 * 86400e3).toISOString();
    await refresh();
    await page.locator('[data-provider="claude"]').getByText('Reading is stale', { exact: false }).waitFor();
    await idleBar.waitFor();
    const guardStale = await page.evaluate(() => ({
      tabCount: document.querySelector('a.sub-tab[href="/usage"] .cnt')?.textContent?.trim(),
      statusText: document.querySelector('.utb-status')?.textContent?.trim() || '',
    }));
    assert.equal(guardStale.tabCount, undefined, 'Usage tab badge must reject expired fresh_until');
    assert.ok(guardStale.statusText.includes('usage unavailable') && !guardStale.statusText.includes('41%'), `top bar status must reject expired fresh_until: ${guardStale.statusText}`);

    // Case 6 (a4.3 & a4.7): real projection shape from quota-history-759.json (partial_pools, gap_spans, zero vs pure gap, day explanations).
    const projected = projectHistory759();
    // Also exercise midnight_gap, negative_step, reset_ambiguity on the first day row for a4.7 day-level explanations.
    projected.usage.per_day[0].midnight_gap = true;
    projected.usage.per_day[0].negative_step = true;
    projected.usage.per_day[0].reset_ambiguity = true;
    payload = projected.usage;
    await refresh();
    await page.locator('[data-usage-partial-legend="1"]').waitFor();
    await idleBar.waitFor();
    const partialAudit = await page.evaluate(() => {
      const cols = [...document.querySelectorAll('.fbar-col')];
      const tips = cols.map(c => c.dataset.tip || '');
      const nov25Col = cols[cols.length - 2];
      const nov26Col = cols[cols.length - 1];
      const nov25Bars = [...(nov25Col?.querySelectorAll('.fbar-one') || [])];
      const nov26Bars = [...(nov26Col?.querySelectorAll('.fbar-one') || [])];
      const segOutline = el => el ? getComputedStyle(el.querySelector('.fbar-seg')).outlineStyle : '';
      return {
        tips,
        nov25GeminiPartial: nov25Bars[2]?.dataset.partial || '',
        nov25GeminiOutline: segOutline(nov25Bars[2]),
        nov25ClaudeGptInterval: nov25Bars[3]?.dataset.interval || '',
        nov25ClaudeGptPartial: nov25Bars[3]?.dataset.partial || '',
        nov25ClaudeGptOutline: segOutline(nov25Bars[3]),
        nov26ClaudePartial: nov26Bars[0]?.dataset.partial || '',
        partialLegend: document.querySelector('[data-usage-partial-legend="1"]')?.textContent?.trim() || '',
      };
    });
    assert.equal(partialAudit.nov25GeminiPartial, '1', '2026-11-25 AGY Gemini (15 pp) must be marked partial');
    assert.equal(partialAudit.nov25GeminiOutline, 'dashed', 'partial bar must render dashed outline');
    assert.equal(partialAudit.nov25ClaudeGptInterval, 'zero', '2026-11-25 AGY Claude (0 pp) must keep zero interval');
    assert.equal(partialAudit.nov25ClaudeGptPartial, '1', '2026-11-25 AGY Claude (0 pp) must also be marked partial');
    assert.equal(partialAudit.nov25ClaudeGptOutline, 'dashed', 'zero partial bar must render dashed outline');
    assert.equal(partialAudit.nov26ClaudePartial, '1', '2026-11-26 Claude (sampler outage) must be marked partial');
    assert.ok(partialAudit.partialLegend.includes('dashed edge: some hours unread'), `missing partial legend: ${partialAudit.partialLegend}`);
    const nov25Tip = partialAudit.tips[partialAudit.tips.length - 2];
    const nov26Tip = partialAudit.tips[partialAudit.tips.length - 1];
    const firstTip = partialAudit.tips[0];
    assert.ok(nov25Tip.includes('AGY Gemini 15 pp (partial: no readings Wed 18:16 \u2013 Thu 14:57)'), `unexpected nov25 tip: ${nov25Tip}`);
    assert.ok(nov25Tip.includes('AGY Claude 0 pp (partial: no readings Wed 18:16 \u2013 Thu 14:57)'), `unexpected nov25 zero-partial tip: ${nov25Tip}`);
    assert.ok(nov25Tip.includes('window reset (no cross-reset delta)'), `expected window_reset explanation in tip: ${nov25Tip}`);
    assert.ok(nov26Tip.includes('Claude 6 pp (partial: no readings Thu 06:25 \u2013 Thu 09:58)'), `unexpected nov26 sampler-outage tip: ${nov26Tip}`);
    assert.ok(firstTip.includes('overnight step omitted') && firstTip.includes('negative step omitted as ambiguous') && firstTip.includes('reset ambiguity omitted'),
      `expected day flag explanations in tip: ${firstTip}`);

    // Pure gap/unavailable (dropped AGY on 2026-11-26) stays unavailable (em-dash, never partial or zero).
    payload = projectHistory759({ dropLastAgy: true }).usage;
    await refresh();
    await page.locator('.fbar-col:last-child .fbar-one[data-interval="unavailable"]').first().waitFor();
    await idleBar.waitFor();
    const gapAudit = await page.evaluate(() => {
      const cols = [...document.querySelectorAll('.fbar-col')];
      const nov26Col = cols[cols.length - 1];
      const nov26Bars = [...(nov26Col?.querySelectorAll('.fbar-one') || [])];
      return {
        nov26GeminiInterval: nov26Bars[2]?.dataset.interval || '',
        nov26GeminiPartial: nov26Bars[2]?.dataset.partial || '',
        nov26GeminiVal: nov26Bars[2]?.querySelector('.fbar-val')?.textContent?.trim() || '',
        nov26Tip: nov26Col?.dataset.tip || '',
      };
    });
    assert.equal(gapAudit.nov26GeminiInterval, 'unavailable', '2026-11-26 dropped AGY Gemini must be pure gap/unavailable');
    assert.equal(gapAudit.nov26GeminiPartial, '', 'pure gap/unavailable bar must not be marked partial');
    assert.equal(gapAudit.nov26GeminiVal, '\u2014', 'pure gap/unavailable bar must render em-dash');
    assert.ok(gapAudit.nov26Tip.includes('AGY Gemini unavailable (gap, not zero)'), `expected pure gap tip: ${gapAudit.nov26Tip}`);

    assert.deepEqual(diag.originViolations, [], `originViolations: ${diag.originViolations}`);
    assert.deepEqual(diag.failedAssets, [], `failedAssets: ${diag.failedAssets}`);
    assert.deepEqual(diag.pageErrors, [], `pageErrors: ${diag.pageErrors}`);
    assert.deepEqual(diag.consoleErrors, [], `consoleErrors: ${diag.consoleErrors}`);
    await ctx.close();
  } catch (error) {
    if (pending.size) console.error('Unfinished usage reads:', [...pending]);
    if (diag?.all().length) console.error(diag.all().join('\n'));
    throw error;
  } finally {
    boardFrame.hold?.resolve();
    await browser.close();
    server.closeAllConnections?.();
    server.close();
  }
}

async function runWidths() {
  const { server, origin } = await startHarnessServer();
  const pw = await loadPlaywright();
  const browser = await pw.chromium.launch({ executablePath: chromiumExecutable(), headless: true });
  try {
    for (const [w, h] of [[1440, 900], [411, 793]]) {
      const touch = TOUCH.has(w);
      const ctx = await createGuardedContext(browser, origin, {
        viewport: { width: w, height: h }, hasTouch: touch, isMobile: touch,
      });
      await ctx.addInitScript(frozenClockScript());
      const page = await ctx.newPage();
      const diag = attachPageDiagnostics(page);
      await page.goto(`${origin}/usage`, { waitUntil: 'networkidle' });
      await page.waitForSelector('[data-usage-loaded="1"]');
      const metrics = await page.evaluate(async () => {
        await document.fonts.ready;
        const chart = document.querySelector('[data-fluid-chart="usage7d"]');
        const body = chart.closest('.panel-body');
        const csBody = getComputedStyle(body);
        const padX = parseFloat(csBody.paddingLeft) + parseFloat(csBody.paddingRight);
        const innerW = body.getBoundingClientRect().width - padX;
        const chartW = chart.getBoundingClientRect().width;
        const plotW = chart.querySelector('.fchart-plot').getBoundingClientRect().width;
        const overflow = document.documentElement.scrollWidth - document.documentElement.clientWidth;
        const fonts = [...document.fonts].filter(f => f.status === 'loaded').map(f => f.family);
        const glyphs = [...document.querySelectorAll('.sg')];
        const badGlyphs = glyphs.filter(g => (g.textContent || '').trim() !== '').length;
        return { innerW, chartW, plotW, overflow, fonts, glyphCount: glyphs.length, badGlyphs };
      });
      assert.ok(Math.abs(metrics.chartW - metrics.innerW) <= 2, `${w}px: chart width ${metrics.chartW} != card inner width ${metrics.innerW}`);
      assert.ok(Math.abs(metrics.plotW - metrics.chartW) <= 2, `${w}px: plot width ${metrics.plotW} != chart width ${metrics.chartW}`);
      assert.ok(metrics.overflow <= 1, `${w}px: horizontal overflow ${metrics.overflow}px`);
      assert.ok(metrics.fonts.some(f => f.includes('CE Source Code Pro')), `${w}px: served face not loaded: ${metrics.fonts}`);
      assert.ok(metrics.glyphCount > 0 && metrics.badGlyphs === 0, `${w}px: status glyphs must be shapes`);
      assert.deepEqual(diag.pageErrors, [], `${w}px pageErrors: ${diag.pageErrors}`);
      assert.deepEqual(diag.consoleErrors, [], `${w}px consoleErrors: ${diag.consoleErrors}`);
      await ctx.close();
    }
  } finally {
    await browser.close();
    server.closeAllConnections?.();
    server.close();
  }
}

async function runResponsivePricing() {
  const usage = buildParityUsage();
  const labelled = projectBoardFixture({}, `
import os, pathlib, tempfile
from om_work import projection

with tempfile.TemporaryDirectory() as directory:
    home = pathlib.Path(directory)
    key = 'os/priority-queue'
    issue = {
        'id': 'os#968', 'repo': 'os', 'number': 968,
        'title': 'Priority queue', 'issue_why': 'Fixture issue',
    }
    board = {'work': [issue], 'agents': [
        {'group': str(home / 'worktrees' / key), 'issue': issue['id']},
    ]}
    current = projection._worktree_usage_metadata(board, None, home, stale=False)
    result = [{'worktree': key, 'usd': 8.5}]
    projection._label_historical_usage_worktrees(result, current, home / 'objectives',
                                                 home=home, owner_uid=os.getuid())
`);
  usage.top_worktrees.unshift(...labelled);
  for (const day of usage.per_day) {
    day.claude_percent = 16.3;
    day.codex_percent = 16.3;
    day.antigravity_percent = null;
    day.agy_gemini_percent = 16.3;
    day.agy_claude_percent = 16.3;
  }
  for (const day of usage.daily) day.providers.agy.cache_hit_ratio = .85;
  usage.api_value.providers.find(row => row.provider === 'agy').usd = 8.6;
  usage.top_worktrees.unshift({ worktree: 'os/issue-900', issue: 900, usd: 8.6 });
  const sharedIssues = [482, 483, 510, 514, 529, 571, 809, 920, 940];
  usage.top_worktrees.unshift({ worktree: 'os/shared', issues: sharedIssues, usd: 12.75 });
  const { server, origin } = await startHarnessServer({
    usageResponder: () => ({ body: { ok: true, tab: { build: { usage } } } }),
  });
  const pw = await loadPlaywright();
  const browser = await pw.chromium.launch({ executablePath: chromiumExecutable(), headless: true });
  try {
    for (const [width, height] of [[1440, 900], [411, 793], [390, 844]]) {
      const ctx = await createGuardedContext(browser, origin, {
        viewport: { width, height }, hasTouch: TOUCH.has(width), isMobile: TOUCH.has(width),
      });
      await ctx.addInitScript(frozenClockScript());
      const page = await ctx.newPage();
      await page.goto(`${origin}/usage`, { waitUntil: 'networkidle' });
      await page.waitForSelector('[data-usage-loaded="1"]');
      await page.evaluate(() => document.fonts.ready);
      for (const selector of ['[data-api-value]', '[data-by-project]', '[data-top-worktrees]']) {
        const panel = page.locator(selector);
        const heading = await panel.locator('.panel-hd').innerText();
        assert.equal(heading.match(/≈ estimates at API list prices/g)?.length, 1, `${width}: ${selector} estimate heading`);
        const mark = panel.getByRole('img', { name: 'estimate at API list prices', exact: true }).first();
        assert.equal(await mark.innerText(), '≈');
        assert.equal(await mark.getAttribute('data-tip'), 'estimate at API list prices');
      }
      assert.equal(await page.locator('[data-api-provider="agy"] .api-amt').innerText(), '≈ $8.60');
      assert.equal(await page.locator('a[href="/steps/os.968"] .wt-cost-n').innerText(), '#968 (Priority queue)');
      assert.equal(await page.locator('[data-usage-chart] .panel-hd a').count(), 0);
      for (const selector of ['.pj-usd', '.wt-cost-usd', '[data-api-value] .kpi-val']) {
        const boxes = await page.locator(selector).evaluateAll(nodes => nodes.map(node => {
          const box = node.getBoundingClientRect();
          const range = document.createRange();
          range.selectNodeContents(node);
          return {
            amount: node.textContent,
            fits: node.clientWidth > 0 && node.scrollWidth <= node.clientWidth
              && [...range.getClientRects()].every(rect => rect.left >= box.left && rect.right <= box.right),
          };
        }));
        assert.ok(boxes.length, `${width}: missing amount boxes for ${selector}`);
        assert.deepEqual(boxes.filter(box => !box.fits), [], `${width}: clipped amounts in ${selector}`);
      }
      for (const unit of ['pct', 'tokens', 'usd']) {
        await page.locator(`[data-usage-unit] [data-unit="${unit}"]`).click();
        const layout = await page.evaluate(() => {
          const overflow = [...document.querySelectorAll('.dash, .dash *')].filter(node => {
            // The numbers disclosure has its own intentional horizontal table scrollport.
            return node.clientWidth && node.scrollWidth > node.clientWidth && !node.closest('.t-scroll');
          }).map(node => `${node.tagName}.${node.className} (${node.scrollWidth}/${node.clientWidth})`);
          const labels = [...document.querySelectorAll('.uch-col .fbar-val')].flatMap(node =>
            [...node.getClientRects()]);
          const collide = labels.some((a, i) => labels.slice(i + 1).some(b =>
            a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom));
          const axis = document.querySelector('.uch-axis > :first-child');
          return {
            pageOverflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
            overflow, collide, labelCount: labels.length, axisHeight: axis.getBoundingClientRect().height,
            axisLine: parseFloat(getComputedStyle(axis).lineHeight),
          };
        });
        assert.deepEqual(layout.overflow, [], `${width}/${unit}: content overflows its box`);
        assert.equal(layout.pageOverflow, 0, `${width}/${unit}: page overflow`);
        assert.equal(layout.collide, false, `${width}/${unit}: colliding daily labels`);
        if (unit === 'pct') assert.ok(layout.labelCount > 0, `${width}/${unit}: quota bar labels must stay visible`);
        if (unit === 'pct') {
          const group = page.locator('.uch-col').first();
          assert.equal(await group.locator('.fbar-one').count(), 4);
          assert.match(await group.getAttribute('aria-label'), /AGY Gemini 16\.3 pp.*AGY Claude 16\.3 pp/);
        }
        assert.equal(layout.axisHeight, layout.axisLine, `${width}/${unit}: axis unit wraps`);
      }
      assert.equal(await page.getByRole('radio', { name: '$', exact: true }).count(), 1);
      assert.match(await page.locator('[data-usage-unit-sub]').innerText(), new RegExp('China time$'));
      const agyLabel = page.locator('[data-cache-provider="agy"] .uch-c-lbl');
      if (width === 1440) assert.equal(await agyLabel.innerText(), 'Antigravity cache');
      const task = page.locator('[data-top-worktrees] a[data-wt-row]').first();
      assert.equal(await task.locator('.wt-cost-n').innerText(), '#900 (Title unavailable)');
      assert.equal(await task.locator('.wt-cost-go').innerText(), '›');
      assert.equal(await task.locator('.wt-cost-usd').innerText(), '≈ $8.60');
      const shared = page.locator('[data-wt-row="os/shared"]');
      assert.equal(await shared.locator('.wt-cost-n').textContent(), sharedIssues.map(n => `#${n}`).join(', '));
      assert.equal(await shared.getAttribute('href'), null);
      await ctx.close();
    }
  } finally {
    await browser.close();
    server.closeAllConnections?.();
    server.close();
  }
}

async function runSlowPaint() {
  const requestHeld = Promise.withResolvers();
  const release = Promise.withResolvers();
  const { server, origin } = await startHarnessServer({
    usageResponder: async () => {
      requestHeld.resolve();
      await release.promise;
      return { status: 200, body: { ok: true, tab: { build: { usage: buildFixtureUsage() } } } };
    },
  });
  const pw = await loadPlaywright();
  const browser = await pw.chromium.launch({ executablePath: chromiumExecutable(), headless: true });
  try {
    const ctx = await createGuardedContext(browser, origin, { viewport: { width: 1440, height: 900 } });
    const page = await ctx.newPage();
    const diag = attachPageDiagnostics(page);
    await page.goto(`${origin}/usage`, { waitUntil: 'domcontentloaded' });
    await requestHeld.promise;
    const firstFrame = await page.evaluate(() => {
      const sheets = [...document.querySelectorAll('head link[rel="stylesheet"]')].map(l => l.getAttribute('href'));
      const inlineStyles = document.querySelectorAll('style').length;
      const bg = getComputedStyle(document.body).backgroundColor;
      const pending = document.querySelector('[data-usage-pending="1"]');
      const rect = pending ? pending.getBoundingClientRect() : null;
      return {
        sheets,
        inlineStyles,
        bg,
        hasReady: document.documentElement.hasAttribute('data-ready'),
        ariaBusy: document.querySelector('main.dash')?.getAttribute('aria-busy'),
        pendingVisible: Boolean(pending && rect && rect.width > 100 && rect.height > 20),
        pendingText: pending?.textContent?.trim() || '',
        loadedCount: document.querySelectorAll('[data-usage-loaded="1"]').length,
      };
    });
    assert.equal(firstFrame.inlineStyles, 0, 'no inline <style> on template page');
    assert.ok(firstFrame.sheets.some(s => s.includes('om-font.css')), 'om-font.css must be linked in <head>');
    assert.ok(firstFrame.sheets.some(s => s.includes('om-ui.css')), 'om-ui.css must be linked in <head>');
    assert.ok(firstFrame.sheets.some(s => s.includes('om-usage.css')), 'om-usage.css must be linked in <head>');
    assert.notEqual(firstFrame.bg, 'rgba(0, 0, 0, 0)', 'body must already be styled on first frame');
    assert.equal(firstFrame.hasReady, false, 'data-ready must stay unset until first draw completes');
    assert.equal(firstFrame.ariaBusy, 'true', 'Usage main must mark aria-busy while pending');
    assert.equal(firstFrame.pendingVisible, true, 'visible initial pending state must be drawn before API responds');
    assert.ok(firstFrame.pendingText.includes('Loading provider quota'), `unexpected pending text: ${firstFrame.pendingText}`);
    assert.equal(firstFrame.loadedCount, 0, 'data-usage-loaded must not be set while API is held');
    release.resolve();
    await page.locator('html[data-ready="1"]').waitFor();
    await page.waitForSelector('[data-usage-loaded="1"]');
    assert.equal(await page.locator('[data-usage-pending="1"]').count(), 0, 'pending state must clear after first draw');
    assert.equal(await page.locator('main.dash[aria-busy]').count(), 0, 'aria-busy must clear after first draw');
    assert.equal(await page.locator('.gauge-card').count(), 3, 'gauge cards must render after releasing response');
    assert.deepEqual(diag.pageErrors, [], `pageErrors: ${diag.pageErrors}`);
    assert.deepEqual(diag.consoleErrors, [], `consoleErrors: ${diag.consoleErrors}`);
    await ctx.close();
  } finally {
    release.resolve();
    await browser.close();
    server.closeAllConnections?.();
    server.close();
  }
}

async function runScreens(subset = '') {
  const targets = subset === 'desk' ? SCREENS.filter(([w]) => !TOUCH.has(w))
    : subset === 'touch' ? SCREENS.filter(([w]) => TOUCH.has(w))
      : SCREENS;
  assert.ok(targets.length > 0, `unknown screens subset: ${subset}`);
  const { server, origin } = await startHarnessServer({
    fixtureOnly: true,
    usageResponder: () => ({ body: { ok: true, tab: { build: { usage: { ...buildFixtureUsage(), ...tokenFixture() } } } } }),
  });
  const pw = await loadPlaywright();
  const browser = await pw.chromium.launch({ executablePath: chromiumExecutable(), headless: true });
  try {
    for (const [w, h] of targets) {
      const touch = TOUCH.has(w);
      const ctx = await createGuardedContext(browser, origin, {
        viewport: { width: w, height: h }, hasTouch: touch, isMobile: touch, deviceScaleFactor: 1,
      });
      await ctx.addInitScript(frozenClockScript());
      const page = await ctx.newPage();
      const diag = attachPageDiagnostics(page);
      await page.goto(`${origin}/usage?${fixtureQuery}`, { waitUntil: 'load' });
      await page.locator('html[data-ready="1"]').waitFor();
      const projects = page.locator('[data-by-project] [data-row-kind="project"] .pj-n');
      await projects.first().waitFor();
      await assertInformativeTooltips(page);
      assert.equal(await projects.count(), 8, `${w}x${h}: Usage must render every fixture project`);
      assert.equal(await page.locator('[data-by-project] [data-row-kind="seat"] .pj-n').count(), 3);
      const check = await page.evaluate(async () => {
        await document.fonts.ready;
        const overflow = document.documentElement.scrollWidth - document.documentElement.clientWidth;
        const bar = document.querySelector('.utb');
        const sub = document.querySelector('.sub-bar');
        const chart = document.querySelector('[data-fluid-chart="usage7d"]');
        const cards = document.querySelectorAll('.gauge-card').length;
        const fonts = [...document.fonts].filter(f => f.status === 'loaded').map(f => f.family);

        // I8: badges/status short (<= 4 words, never wraps) and no kit parts inside running text runs
        const badges = [...document.querySelectorAll('.badge, .st:not([data-fc-warn])')].filter(b => b.getBoundingClientRect().width > 0);
        const brokenBadges = badges.filter(b => {
          const r = b.getBoundingClientRect();
          const words = (b.textContent || '').trim().split(/\s+/).filter(Boolean);
          return r.height > 26 || words.length > 4;
        }).map(b => b.textContent.trim());
        const kitInText = [...document.querySelectorAll('p, .fc-note, .kpi-sub')]
          .flatMap(p => [...p.querySelectorAll('.badge, .chip, .btn, .st, .pmk')])
          .length;

        // I11: the drawn sizes are the same on mouse and touch.
        const drawnFaults = [];
        for (const button of document.querySelectorAll('.sub-tab, .utb .btn')) {
          const { width, height } = button.getBoundingClientRect();
          if (width && height && Math.abs(height - 24) > 0.5) {
            drawnFaults.push(button.className + ': h=' + height + ' expected 24');
          }
        }
        return {
          overflow,
          topBars: document.querySelectorAll('.utb').length,
          usagePages: document.querySelectorAll('[data-om-mount="usage"]').length,
          barH: bar ? Math.round(bar.getBoundingClientRect().height) : 0,
          subAfterBar: Boolean(bar && bar.nextElementSibling === sub),
          hasChart: Boolean(chart && chart.getBoundingClientRect().width > 100),
          cards,
          servedFont: fonts.some(f => f.includes('CE Source Code Pro')),
          brokenBadges,
          kitInText,
          drawnFaults,
        };
      });
      assert.ok(check.overflow <= 1, `${w}x${h}: horizontal overflow ${check.overflow}px`);
      assert.equal(check.topBars, 1, `${w}x${h}: expected exactly 1 top bar`);
      assert.equal(check.usagePages, 1, `${w}x${h}: expected exactly 1 Usage page`);
      assert.equal(check.barH, 40, `${w}x${h}: bar height ${check.barH}`);
      assert.equal(check.subAfterBar, true, `${w}x${h}: .sub-bar must follow .utb directly`);
      assert.equal(check.hasChart, true, `${w}x${h}: fluid chart missing or collapsed`);
      assert.equal(check.cards, 3, `${w}x${h}: expected 3 gauge cards`);
      assert.equal(check.servedFont, true, `${w}x${h}: served face not loaded`);
      assert.deepEqual(check.brokenBadges, [], `${w}x${h}: I8 broken/long badges: ${check.brokenBadges}`);
      assert.equal(check.kitInText, 0, `${w}x${h}: I8 kit part found inside running text`);
      assert.deepEqual(check.drawnFaults, [], `${w}x${h}: I11 drawn size faults: ${check.drawnFaults}`);
      if (touch) {
        const compact = await compactTouchLayout(page, { root: '[data-page-root]' });
        assert.ok(compact.n.controls > 0);
        assert.deepEqual(compact.faults, []);
      }
      const layoutV3 = await runLayoutV3Check(page, w, h);
      assert.equal(layoutV3.n.frames, 1, `${w}x${h}: layout v3Check expected 1 frame`);
      assert.ok(layoutV3.n.texts > 0 && layoutV3.n.controls > 0, `${w}x${h}: layout v3Check must inspect texts & controls`);
      assert.deepEqual(layoutV3.faults, [], `${w}x${h}: V1-V4/D49 layout faults:\n${layoutV3.faults.join('\n')}`);
      const align = await checkPageAlignment(page, { tol: 0.5 });
      assert.ok(align.controls > 0, `${w}x${h}: expected positive alignment controls, got ${align.controls}`);
      assert.deepEqual(align.faults, [], `${w}x${h}: 0.5px alignment faults:\n${align.faults.join('\n')}`);
      assert.deepEqual(diag.pageErrors, [], `${w}x${h} pageErrors: ${diag.pageErrors}`);
      assert.deepEqual(diag.consoleErrors, [], `${w}x${h} consoleErrors: ${diag.consoleErrors}`);
      await ctx.close();
    }
  } finally {
    await browser.close();
    server.closeAllConnections?.();
    server.close();
  }
}

async function runLegacyNavigation() {
  const { server, origin } = await startHarnessServer({ withLegacyOm: true });
  const pw = await loadPlaywright();
  const browser = await pw.chromium.launch({ executablePath: chromiumExecutable(), headless: true });
  try {
    const ctx = await createGuardedContext(browser, origin, { viewport: { width: 1440, height: 900 } });
    const page = await ctx.newPage();
    const diag = attachPageDiagnostics(page);
    const unexpectedPageErrors = [];
    // Cross-document MPA navigation between two module-script pages under Playwright's route.fulfill
    // guard can race Blink's internal @view-transition opt-in check (empty JS stack); keep every JS error fatal.
    page.on('pageerror', e => {
      const isBlinkMpaAbort = e?.name === 'InvalidStateError' && !e?.stack
        && e?.message === 'Transition was aborted because of invalid state. ViewTransition opt-in disabled';
      if (!isBlinkMpaAbort) unexpectedPageErrors.push(`${e?.name || 'Error'}: ${e?.message || e}`);
    });
    await page.goto(`${origin}/agents`, { waitUntil: 'load' });
    await page.locator('html[data-ready="1"]').waitFor();
    const usageTab = page.locator('.sub-tabs .sub-tab', { hasText: 'Usage' }).first();
    await usageTab.waitFor({ state: 'visible', timeout: 10000 });
    const [docRes] = await Promise.all([
      page.waitForResponse(res => new URL(res.url()).pathname === '/usage' && res.request().resourceType() === 'document'),
      page.waitForURL(`${origin}/usage`),
      usageTab.click(),
    ]);
    assert.equal(docRes.status(), 200, `expected 200 document response for /usage, got ${docRes.status()}`);
    assert.ok((docRes.headers()['content-type'] || '').includes('text/html'), `expected HTML document for /usage, got ${docRes.headers()['content-type']}`);
    await page.locator('html[data-ready="1"]').waitFor();
    await page.waitForSelector('[data-usage-loaded="1"]');
    const arrived = await page.evaluate(() => ({
      path: location.pathname,
      mountCount: document.querySelectorAll('[data-om-mount="usage"]').length,
      hasLegacyCss: [...document.querySelectorAll('link[rel="stylesheet"]')].some(l => (l.getAttribute('href') || '').includes('om.css')),
      hasUsageCss: [...document.querySelectorAll('link[rel="stylesheet"]')].some(l => (l.getAttribute('href') || '').includes('om-usage.css')),
      hasUsageScript: [...document.querySelectorAll('script[src]')].some(s => (s.getAttribute('src') || '').includes('om-page-usage.js')),
    }));
    assert.equal(arrived.path, '/usage');
    assert.equal(arrived.mountCount, 1);
    assert.equal(arrived.hasLegacyCss, false, 'renovation /usage must not load legacy om.css');
    assert.equal(arrived.hasUsageCss, true, 'renovation /usage must load om-usage.css');
    assert.equal(arrived.hasUsageScript, true, 'renovation /usage must load om-page-usage.js');
    assert.deepEqual(unexpectedPageErrors, [], `pageErrors: ${unexpectedPageErrors}`);
    assert.deepEqual(diag.consoleErrors, [], `consoleErrors: ${diag.consoleErrors}`);
    assert.deepEqual(diag.failedAssets, [], `failedAssets: ${diag.failedAssets}`);
    assert.deepEqual(diag.originViolations, [], `originViolations: ${diag.originViolations}`);
    await ctx.close();
  } finally {
    await browser.close();
    server.closeAllConnections?.();
    server.close();
  }
}

// D97 drawing (#884): the unit switch, today's forecast caps, the aligned cache-hit row and folded numbers, the gauges'
// speed now, API price model disclosures and the ten named task worktrees, each from #865's published fields, plus the
// missing and partial readings the page must name instead of guessing.
async function runD97() {
  const FX = JSON.parse(readFileSync(join(FIXTURES_DIR, 'fixtures.json'), 'utf8'));
  const pinned = buildParityUsage(FX.usage);
  // Exercise a partially measured week separately from the fully measured v3.2.10 parity sample.
  const base = {
    ...pinned,
    daily: pinned.daily.map(day => ({
      ...day, providers: { ...day.providers, agy: { tokens: null, usd: null, cache_hit_ratio: null, partial: false } },
    })),
    api_value: {
      ...pinned.api_value,
      total_usd: pinned.api_value.providers.filter(p => p.provider !== 'agy').reduce((sum, p) => sum + p.usd, 0),
      providers: pinned.api_value.providers.map(p => p.provider === 'agy'
        ? { ...p, usd: null, tokens: null, models: [], output_tokens_15m: null, cache_write_unsplit: false }
        : p),
    },
  };
  let payload = base;
  const { server, origin } = await startHarnessServer({
    usageResponder: () => ({ status: 200, body: { ok: true, tab: { build: { usage: payload } } } }),
  });
  const pw = await loadPlaywright();
  const browser = await pw.chromium.launch({ executablePath: chromiumExecutable(), headless: true });
  const refresh = async (page, next, ready) => {
    payload = next;
    await page.clock.fastForward(30_000);
    await page.waitForFunction(ready);
  };
  try {
    const ctx = await createGuardedContext(browser, origin, { viewport: { width: 1440, height: 900 }, colorScheme: 'dark' });
    const page = await ctx.newPage();
    await page.clock.install({ time: new Date(Date.parse('2026-12-03T16:18:00+08:00')) });
    const diag = attachPageDiagnostics(page);
    await page.goto(`${origin}/usage`, { waitUntil: 'networkidle' });
    await page.waitForSelector('[data-usage-loaded="1"]');

    const chartState = () => page.evaluate(() => {
      const chart = document.querySelector('[data-fluid-chart="usage7d"]');
      const plot = chart.querySelector('.fchart-plot');
      const cols = [...plot.querySelectorAll('.uch-col')];
      const cacheRows = [...chart.querySelectorAll('.uch-c-row')];
      return {
        unit: chart.dataset.usageActive,
        checked: [...chart.querySelectorAll('[data-usage-unit] [role="radio"]')].map(b => `${b.dataset.unit}:${b.getAttribute('aria-checked')}`),
        sub: document.querySelector('[data-usage-unit-sub]').textContent,
        summary: document.querySelector('[data-usage-summary]').textContent,
        days: cols.length,
        dayLabels: [...chart.querySelectorAll('.uch-axis span')].map(s => s.textContent),
        plotW: Math.round(plot.getBoundingClientRect().width),
        ticks: [...plot.querySelectorAll('.fy span')].map(s => s.textContent),
        bars: cols.map(c => c.querySelectorAll('.fbar-seg').length),
        vals: cols.map(c => [...c.querySelectorAll('.fbar-val')].map(v => v.textContent).join('/')),
        caps: [...cols[6].querySelectorAll('.fbar-cap')].map(cap => cap.dataset.tip),
        todayTip: cols[6].dataset.tip,
        cache: cacheRows.map(r => `${r.dataset.cacheProvider}:${[...r.querySelectorAll('.uch-c-cell')].map(c => c.dataset.cacheShade || (c.classList.contains('is-none') ? '-' : '?')).join('')}`),
        cacheTips: cacheRows.map(r => r.querySelector('.uch-c-cell').dataset.tip),
        aligned: cacheRows.every(r => [...r.querySelectorAll('.uch-c-cell')].every((cell, i) => {
          const c = cell.getBoundingClientRect();
          const b = cols[i].getBoundingClientRect();
          return Math.abs((c.left + c.right) / 2 - (b.left + b.right) / 2) <= 1.5 && c.left >= b.left - 1 && c.right <= b.right + 1;
        })),
        tableOpen: chart.querySelector('details.uch-nums').open,
        tableHead: [...chart.querySelectorAll('.uch-tbl thead th')].map(th => `${th.textContent}${th.classList.contains('is-unit') ? '*' : ''}`),
        firstRow: [...chart.querySelector('.uch-tbl tbody tr').children].map(td => td.textContent),
        todayRows: [...chart.querySelectorAll('.uch-tbl tbody tr.is-today')].map(tr => [...tr.children].slice(1).map(td => td.textContent).join('|')),
        stored: history.state?.ceUsageUnit ?? null,
        probe: history.state?.probe ?? null,
      };
    });

    const pct = await chartState();
    assert.deepEqual(pct.checked, ['pct:true', 'tokens:false', 'usd:false']);
    assert.equal(pct.sub, 'percentage points · China time');
    assert.equal(pct.summary, 'Claude 84% cache hit · Codex not measured');
    assert.equal(pct.days, 7);
    assert.deepEqual(pct.dayLabels, ['pp', 'Thu', 'Fri', 'Sat', 'Sun', 'Mon', 'Tue', 'Wed']);
    assert.deepEqual(pct.ticks, ['0', '6', '12', '18', '24']);
    assert.deepEqual(pct.bars, [3, 3, 3, 3, 3, 3, 3]);
    assert.equal(pct.vals[6], '11/7/6');
    // Today's caps project the measured pace over the whole China day (16:18 is 67.9% of it).
    assert.deepEqual(pct.caps, [
      'Claude today: 11 pp so far · 16.2 pp forecast (projected from today’s elapsed China time)',
      'Codex today: 7 pp so far · 10.3 pp forecast (projected from today’s elapsed China time)',
      'Antigravity today: 6 pp so far · 8.8 pp forecast (projected from today’s elapsed China time)',
    ]);
    assert.ok(pct.todayTip.startsWith('Wed 3 Dec (today): Claude 11 pp so far, 16.2 pp forecast (projected from today’s elapsed China time)'), pct.todayTip);
    assert.deepEqual(pct.cache, ['claude:2321445', 'codex:-------']);
    assert.deepEqual(pct.cacheTips, ['Claude Thu 27 Nov: 79% cache hit', 'Codex Thu 27 Nov: cache hit not measured']);
    assert.equal(pct.aligned, true, 'cache cells must sit on their day bars');
    assert.equal(pct.tableOpen, false, 'Show numbers starts folded');
    assert.deepEqual(pct.tableHead, ['Day', 'Provider', 'Quota %*', 'Tokens', '$ ≈', 'Cache hit']);
    assert.deepEqual(pct.firstRow, ['Thu 27 Nov', 'Claude', '14 pp', '16.4 M', '≈ $77', '79%']);
    assert.deepEqual(pct.todayRows, [
      'Claude|11 pp (projected 16.2)|13.1 M (projected 19.3 M)|≈ $62 (projected ≈ $91.29)|92%',
      'Codex|7 pp (projected 10.3)|5.4 M (projected 8.0 M)|≈ $23 (projected ≈ $33.86)|not measured',
      'Antigravity|6 pp (projected 8.8)|not measured|not measured|—',
    ]);

    assert.equal(pct.stored, null, 'a fresh entry holds no unit and draws Quota');
    // v3.2.10: one note under the cache rows names how today's cap is projected, at the reading's China time.
    assert.deepEqual(await page.evaluate(() => [...document.querySelectorAll('[data-usage-pace-note]')].map(n => ({
      text: n.textContent, afterCache: n.previousElementSibling?.matches('[data-usage-cache]') ?? false,
    }))), [{ text: 'The lighter cap on today’s bar is projected from today’s pace (so far ÷ the elapsed China day, 16:18).', afterCache: true }]);

    // Unrelated state on this history entry survives the unit being written beside it.
    await page.evaluate(() => history.replaceState({ ...history.state, probe: 'kept' }, ''));
    await page.locator('details.uch-nums > summary').click();
    await page.locator('[data-usage-unit] [data-unit="tokens"]').click();
    const tokens = await chartState();
    assert.equal(tokens.unit, 'tokens');
    assert.equal(tokens.sub, 'millions of tokens · China time');
    assert.equal(tokens.stored, 'tokens');
    assert.equal(tokens.probe, 'kept', 'the unit is written beside, never over, other history state');
    assert.equal(await page.evaluate(() => location.pathname + location.search + location.hash), '/usage', 'the unit never travels in the URL');
    assert.equal(tokens.days, pct.days);
    assert.equal(tokens.plotW, pct.plotW, 'the switch keeps the plot width');
    assert.deepEqual(tokens.cache, pct.cache, 'the switch keeps the cache row');
    assert.equal(tokens.aligned, true);
    assert.deepEqual(tokens.ticks, ['0', '8', '16', '24', '32']);
    assert.deepEqual(tokens.bars, [2, 2, 2, 2, 2, 2, 2], 'Antigravity has no token records (U13)');
    assert.equal(tokens.vals[0], '16.4/6.8');
    assert.deepEqual(tokens.caps, [
      'Claude today: 13.1 M tokens so far · 19.3 M tokens forecast (projected from today’s elapsed China time)',
      'Codex today: 5.4 M tokens so far · 8.0 M tokens forecast (projected from today’s elapsed China time)',
    ]);
    assert.equal(tokens.tableOpen, true, 'the numbers stay open across the switch');
    assert.deepEqual(tokens.tableHead, ['Day', 'Provider', 'Quota %', 'Tokens*', '$ ≈', 'Cache hit']);

    await page.locator('[data-usage-unit] [data-unit="usd"]').click();
    const dollars = await chartState();
    assert.equal(dollars.sub, '≈ estimates at API list prices · China time');
    assert.deepEqual(dollars.ticks, ['0', '40', '80', '120', '160']);
    assert.equal(dollars.vals[4], '124/49');
    assert.equal(dollars.plotW, pct.plotW);

    assert.equal(dollars.stored, 'usd');
    assert.equal(dollars.probe, 'kept');

    // A refresh keeps the chosen unit; a full reload of the same entry reads it back from that entry's history state.
    await refresh(page, { ...base }, () => true);
    await page.waitForFunction(() => document.querySelector('[data-fluid-chart="usage7d"]')?.dataset.usageActive === 'usd');
    await page.reload({ waitUntil: 'networkidle' });
    await page.waitForSelector('[data-usage-loaded="1"]');
    const reloaded = await chartState();
    assert.equal(reloaded.unit, 'usd');
    assert.deepEqual(reloaded.checked, ['pct:false', 'tokens:false', 'usd:true']);
    assert.equal(reloaded.sub, '≈ estimates at API list prices · China time');
    assert.deepEqual(reloaded.ticks, dollars.ticks);
    assert.equal(reloaded.stored, 'usd');
    assert.equal(reloaded.probe, 'kept', 'unrelated history state survives the reload');
    await page.locator('[data-usage-unit] [data-unit="pct"]').click();
    const back = await chartState();
    assert.deepEqual(back.ticks, pct.ticks);
    assert.deepEqual(back.vals, pct.vals);
    assert.equal(back.probe, 'kept');

    // A fresh history entry with no other state starts on Quota, whatever an earlier entry chose.
    // Chromium turns a same-URL navigation into a reload of the current entry, so leave it first.
    await page.locator('[data-usage-unit] [data-unit="tokens"]').click();
    await page.goto('about:blank');
    await page.goto(`${origin}/usage`, { waitUntil: 'networkidle' });
    await page.waitForSelector('[data-usage-loaded="1"]');
    const fresh = await chartState();
    assert.equal(fresh.unit, 'pct');
    assert.deepEqual(fresh.checked, pct.checked);
    assert.equal(fresh.sub, pct.sub);
    assert.equal(fresh.stored, null);
    assert.equal(fresh.probe, null);
    assert.deepEqual(fresh.ticks, pct.ticks);
    assert.deepEqual(fresh.vals, pct.vals);

    // Gauges: speed now from the 15-minute output; Antigravity is published as not measured (U13).
    const speeds = () => page.evaluate(() => Object.fromEntries([...document.querySelectorAll('[data-fc-line]')].map(line => [
      line.dataset.fcLine, line.querySelector('[data-fc-now]')?.textContent ?? null,
    ])));
    assert.deepEqual(await speeds(), {
      claude: 'now 340 tokens/min', codex: 'now 190 tokens/min', 'agy-gemini': null, 'agy-claude': null,
    });
    // #865 publishes one Antigravity rate: it is drawn once at provider level, never copied to a pool.
    const agyNow = () => page.evaluate(() => [...document.querySelectorAll('[data-provider="antigravity"] [data-fc-now]')].map(n => n.textContent));
    assert.deepEqual(await agyNow(), ['now not measured']);
    // v3.2.10 item 8: the pool count stays in the heading; the one rate closes the card, across both pools.
    assert.equal(await page.locator('[data-provider="antigravity"] > .g-top > .t-m').innerText(), '2 pools');
    const agyNowRow = page.locator('[data-provider="antigravity"] > [data-fc-provider-now="antigravity"]');
    assert.deepEqual(await agyNowRow.evaluate(row => ({
      last: row === row.parentElement.lastElementChild, parts: [...row.children].map(part => part.textContent),
    })), { last: true, parts: ['now not measured', 'across both pools'] });
    assert.match(await page.locator('.fc-note').innerText(), /Speed now is the average over the last 15 minutes\.$/);
    const withRates = rates => ({
      ...base,
      api_value: { ...base.api_value, providers: base.api_value.providers.map(row => rates(row)) },
    });
    await refresh(page, withRates(row => row.provider === 'agy' ? { ...row, output_tokens_15m: 0 }
      : row.provider === 'codex' ? { ...row, output_tokens_15m: 7 } : row),
    () => document.querySelector('[data-agy-now] [data-fc-now]')?.textContent === 'idle');
    assert.deepEqual(await speeds(), {
      claude: 'now 340 tokens/min', codex: 'now 1 tokens/min', 'agy-gemini': null, 'agy-claude': null,
    });
    assert.deepEqual(await agyNow(), ['idle']);
    await refresh(page, withRates(row => row.provider === 'agy' ? { ...row, output_tokens_15m: 3900 } : row),
      () => document.querySelector('[data-agy-now] [data-fc-now]')?.textContent === 'now 260 tokens/min');
    assert.deepEqual(await agyNow(), ['now 260 tokens/min']);
    await refresh(page, withRates(row => {
      const { output_tokens_15m: _gone, ...rest } = row;
      return rest;
    }), () => !document.querySelector('[data-fc-now]'));
    assert.match(await page.locator('.fc-note').innerText(), /It is an estimate; the solid part is measured\.$/);

    // API prices: provider disclosures open into models whose bars match their share of the provider's estimate.
    await refresh(page, base, () => document.querySelectorAll('[data-fc-now]').length === 3);
    const api = await page.evaluate(() => [...document.querySelectorAll('[data-api-value] [data-api-provider]')].map(p => ({
      provider: p.dataset.apiProvider, tag: p.tagName, open: p.open ?? null,
      head: (p.querySelector('summary') || p).innerText.replace(/\s+/g, ' ').trim(),
      rows: [...p.querySelectorAll('.api-m-row')].map(r => `${r.querySelector('.api-m-n').textContent}|${r.querySelector('.pj-t i')?.style.width ?? ''}|${r.querySelector('.pj-p')?.textContent ?? ''}|${r.querySelector('.api-m-usd').textContent}`),
    })));
    assert.deepEqual(api, [
      { provider: 'claude', tag: 'DETAILS', open: true, head: 'Claude ≈ $549', rows: [
        'opus-5-5|62%|62%|≈ $342', 'sonnet-5-5|27%|27%|≈ $148', 'fable-5-2|11%|11%|≈ $59'] },
      { provider: 'codex', tag: 'DETAILS', open: true, head: 'OpenAI Codex ≈ $215', rows: [
        'gpt-6.2-sol|78%|78%|≈ $168', 'gpt-5.4-codex|22%|22%|≈ $47'] },
      { provider: 'agy', tag: 'DIV', open: null, head: 'Antigravity not measured no token records', rows: [] },
    ]);
    await page.locator('[data-api-provider="claude"] > summary').click();
    assert.equal(await page.locator('[data-api-provider="claude"]').evaluate(d => d.open), false, 'a provider folds');

    // Biggest task worktrees: ten named rows at most, linked to their Task page, scaled to the costliest.
    const worktrees = () => page.evaluate(() => {
      const panel = document.querySelector('[data-top-worktrees]');
      if (!panel) return null;
      return {
        inPrices: Boolean(panel.closest('[data-api-value]')),
        header: panel.querySelector('[data-wt-summary]').textContent,
        rows: [...panel.querySelectorAll('.wt-cost-row')].map(r => `${r.getAttribute('href') ?? '-'}|${r.querySelector('.wt-cost-n').textContent}|${r.querySelector('.wt-cost-bar i').style.width}|${r.querySelector('.wt-cost-usd').textContent}`),
      };
    });
    const wt = await worktrees();
    assert.equal(wt.inPrices, false);
    assert.equal(wt.header, '23 tasks this week · typical ≈ $2.97 · costliest ≈ $14 · ≈ estimates at API list prices');
    assert.equal(wt.rows.length, 10);
    assert.equal(wt.rows[0], '/steps/os.741|#741 (Agent Map parenting)|100%|≈ $14');
    assert.equal(wt.rows[1], '/steps/os.745|#745 (Waiting panel flicker)|81.4%|≈ $11.40');
    await refresh(page, {
      ...base,
      top_worktrees: [
        { worktree: 'pod/review-cap', usd: 20.5 },
        { worktree: 'os/900-x', usd: 10, issue: 900 },
        ...base.top_worktrees, { worktree: 'os/extra', usd: 1, issue: 999, title: 'Never drawn' },
      ],
      worktree_summary: { task_count: 1, priced_task_count: 1, median_usd: null, partial: true },
    }, () => document.querySelector('[data-wt-summary]')?.textContent.startsWith('1 task read'));
    const capped = await worktrees();
    assert.equal(capped.header, '1 task read · costliest ≈ $20.50 · ≈ estimates at API list prices');
    assert.equal(capped.rows.length, 10, 'the panel never draws more than ten rows');
    assert.equal(capped.rows[0], '-|pod/review-cap|100%|≈ $20.50');
    assert.equal(capped.rows[1], '/steps/os.900|#900 (Title unavailable)|48.8%|≈ $10');
    assert.ok(!capped.rows.some(r => r.includes('Never drawn')));

    // Gap 3 (#997): seat rows always appear in fixed order Analysts, Leads, Director even when sparse/omitted or sorted differently.
    // Model both an older sparse snapshot with unmeasured Antigravity (0% / 0% / —) and all three API providers measured (0% / 0% / 0%).
    const sparseSeats = [
      { kind: 'seat', name: 'leads', usd: 82, claude_tokens: 10, codex_tokens: 8, agy_tokens: 9, claude_share_percent: 10, codex_share_percent: 8, agy_share_percent: 9 },
      { kind: 'seat', name: 'analysts', usd: 164, claude_tokens: 19, codex_tokens: 16, agy_tokens: 18, claude_share_percent: 19, codex_share_percent: 16, agy_share_percent: 18 },
    ];
    const zeroDirectorSparse = {
      ...base,
      by_project: [...base.by_project.filter(r => r.kind !== 'seat'), ...sparseSeats],
    };
    const directorRow = page.locator('[data-by-project] [data-row-kind="seat"][data-seat-key="director"]');
    await refresh(page, zeroDirectorSparse, () =>
      document.querySelector('[data-by-project] [data-row-kind="seat"][data-seat-key="director"] .pj-usd')?.textContent === '—'
      && document.querySelector('[data-by-project] [data-row-kind="seat"][data-seat-key="director"] [data-token-provider="agy"] .pj-p')?.textContent === '—');
    assert.deepEqual(
      await page.locator('[data-by-project] [data-row-kind="seat"] .pj-n > :first-child').allTextContents(),
      ['Analysts', 'Leads', 'Director'],
    );
    assert.equal(await directorRow.locator('.pj-usd').innerText(), '—');
    assert.deepEqual(await directorRow.locator('.pj-b .pj-p').allTextContents(), ['0%', '0%', '—']);

    const zeroDirectorMeasured = {
      ...pinned,
      by_project: [...pinned.by_project.filter(r => r.kind !== 'seat'), ...sparseSeats],
    };
    await refresh(page, zeroDirectorMeasured, () =>
      document.querySelector('[data-by-project] [data-row-kind="seat"][data-seat-key="director"] [data-token-provider="agy"] .pj-p')?.textContent === '0%');
    assert.deepEqual(
      await page.locator('[data-by-project] [data-row-kind="seat"] .pj-n > :first-child').allTextContents(),
      ['Analysts', 'Leads', 'Director'],
    );
    assert.equal(await directorRow.locator('.pj-usd').innerText(), '—');
    assert.deepEqual(await directorRow.locator('.pj-b .pj-p').allTextContents(), ['0%', '0%', '0%']);

    // Absent readings (8.A): unpriced models stay inside their provider, Codex is plainly not measured, and the
    // empty worktrees panel is omitted.
    const absent = buildParityUsage(FX.usage.absent);
    await refresh(page, absent, () => !document.querySelector('[data-top-worktrees]'));
    const absentApi = await page.evaluate(() => [...document.querySelectorAll('[data-api-value] [data-api-provider]')].map(p => `${p.dataset.apiProvider}:${p.innerText.replace(/\s+/g, ' ').trim()}`));
    assert.deepEqual(absentApi, [
      'claude:Claude ≈ $512 opus-5-5 68% ≈ $348 sonnet-5-5 32% ≈ $164 claude-fable-5-2 no list price 1.84 M tokens counted',
      'codex:OpenAI Codex not measured no token records',
      'agy:Antigravity not measured no token records',
    ]);
    assert.equal((await speeds()).codex, 'now not measured');
    assert.equal(await page.locator('[data-by-project] [data-by-project-empty]').count(), 1);
    assert.equal(await page.locator('[data-by-project] [data-agy-not-measured]').count(), 0);
    assert.equal(await page.locator('[data-by-project] > :not(.panel-hd)').count(), 1);

    // Partial and missing daily readings: a partial pool on today draws no cap; no daily counts draw no cache row,
    // no summary and no Tokens bars, while the quota chart stays.
    const partialToday = {
      ...base,
      per_day: base.per_day.map((d, i) => (i === 6 ? { ...d, partial_pools: ['codex'] } : d)),
      daily: base.daily.map((d, i) => (i === 13 ? { ...d, providers: { ...d.providers, claude: { ...d.providers.claude, partial: true } } } : d)),
    };
    await refresh(page, partialToday, () => document.querySelectorAll('.uch-col.is-today .fbar-cap').length === 2);
    const partial = await chartState();
    assert.deepEqual(partial.caps.map(t => t.split(' today')[0]), ['Claude', 'Antigravity']);
    const { daily: _daily, ...noDaily } = base;
    await refresh(page, noDaily, () => !document.querySelector('.uch-c-row'));
    const bare = await chartState();
    assert.equal(bare.summary, '');
    assert.deepEqual(bare.bars, [3, 3, 3, 3, 3, 3, 3]);
    assert.ok(bare.todayRows.every(r => r.includes('not measured|not measured|—')), bare.todayRows.join('\n'));
    const emptyNote = () => page.evaluate(() => {
      const note = document.querySelector('[data-usage-unit-empty]');
      return note ? `${note.dataset.usageUnitEmpty}: ${note.textContent}` : null;
    });
    await page.locator('[data-usage-unit] [data-unit="tokens"]').click();
    assert.equal(await emptyNote(), 'tokens: No token counts were read for these days.');
    await page.locator('[data-usage-unit] [data-unit="pct"]').click();
    // Token counts without quota history still draw the week on the same day grid; Quota % names the missing history.
    await refresh(page, { ...base, per_day: [] }, () => document.querySelector('[data-usage-unit-empty="pct"]'));
    assert.equal(await emptyNote(), 'pct: No daily quota history yet; this chart fills in as bounded China-local hourly snapshots accumulate.');
    await page.locator('[data-usage-unit] [data-unit="tokens"]').click();
    const tokensOnly = await chartState();
    assert.equal(tokensOnly.days, 7);
    assert.deepEqual(tokensOnly.dayLabels.slice(1), ['Fri', 'Sat', 'Sun', 'Mon', 'Tue', 'Wed', 'Thu']);
    assert.deepEqual(tokensOnly.bars, [2, 2, 2, 2, 2, 2, 2]);
    assert.equal(tokensOnly.cache.length, 2);
    assert.equal(tokensOnly.aligned, true);
    await page.locator('[data-usage-unit] [data-unit="pct"]').click();

    // Antigravity cache is drawn only once measured: no row and no summary entry while every day is unmeasured,
    // a row once a day is measured, and a summary entry once the week is measured. Codex keeps its hatched row.
    const agyCacheDays = (ratios, week) => ({
      ...pinned,
      daily: pinned.daily.map((d, i) => (i < 7 ? d : {
        ...d, providers: { ...d.providers, agy: { ...d.providers.agy, cache_hit_ratio: ratios[i - 7] } },
      })),
      api_value: {
        ...pinned.api_value,
        providers: pinned.api_value.providers.map(p => (p.provider === 'agy' ? { ...p, cache: { cache_hit_ratio: week } } : p)),
      },
    });
    await refresh(page, agyCacheDays(Array(7).fill(null), null),
      () => document.querySelector('[data-api-provider="agy"] [data-api-prov-note]') && !document.querySelector('[data-usage-unit-empty]'));
    const agyUnmeasured = await chartState();
    assert.deepEqual(agyUnmeasured.cache, ['claude:2321445', 'codex:-------']);
    assert.equal(agyUnmeasured.summary, 'Claude 84% cache hit · Codex not measured');
    assert.equal(agyUnmeasured.todayRows[2].split('|').pop(), 'not measured', 'the table still names the unmeasured cache');
    assert.equal(await page.locator('[data-api-provider="agy"] [data-api-prov-note]').innerText(),
      'Cache writes are not split out by Antigravity; counted at standard input rates.');
    assert.equal(await page.locator('#usage-api-estimate-basis').innerText(),
      'Estimates use measured tokens and pinned API list prices; they are not billing totals.');
    await refresh(page, agyCacheDays([null, null, null, null, null, 0.81, 0.92], null),
      () => document.querySelector('[data-cache-provider="agy"]'));
    const agyDays = await chartState();
    assert.deepEqual(agyDays.cache, ['claude:2321445', 'codex:-------', 'agy:-----35']);
    assert.equal(agyDays.aligned, true);
    assert.equal(agyDays.summary, 'Claude 84% cache hit · Codex not measured', 'no week value, no Antigravity summary entry');
    await refresh(page, agyCacheDays([null, null, null, null, null, 0.81, 0.92], 0.87),
      () => document.querySelector('[data-usage-summary]')?.textContent.includes('Antigravity'));
    assert.equal((await chartState()).summary, 'Claude 84% cache hit · Codex not measured · Antigravity 87% cache hit');

    assert.deepEqual(diag.pageErrors, [], 'pageErrors');
    assert.deepEqual(diag.consoleErrors, [], 'consoleErrors');
    await ctx.close();

    // The projection method: today so far divided by the elapsed share of the China day; no cap in its first hour,
    // and none when the reading is for a day other than today.
    payload = base;
    for (const [iso, claudeCap] of [['2026-12-03T12:00:00+08:00', '22 pp'], ['2026-12-03T00:30:00+08:00', null], ['2026-12-04T15:00:00+08:00', null]]) {
      const probe = await createGuardedContext(browser, origin, { viewport: { width: 1440, height: 900 }, colorScheme: 'dark' });
      const probePage = await probe.newPage();
      await probePage.clock.install({ time: new Date(Date.parse(iso)) });
      await probePage.goto(`${origin}/usage`, { waitUntil: 'networkidle' });
      await probePage.waitForSelector('[data-usage-loaded="1"]');
      const caps = await probePage.evaluate(() => [...document.querySelectorAll('.uch-col.is-today .fbar-cap')].map(c => c.dataset.tip));
      if (claudeCap) assert.equal(caps[0], `Claude today: 11 pp so far · ${claudeCap} forecast (projected from today’s elapsed China time)`, iso);
      else assert.deepEqual(caps, [], iso);
      await probe.close();
    }
  } finally {
    await browser.close();
    server.closeAllConnections?.();
    server.close();
  }
  console.log('d97 ok');
}

async function runUsageSummary(screenArg) {
  const ALL = [[390, 844], [411, 793], [750, 665], [1440, 900]];
  const targets = screenArg
    ? ALL.filter(([w, h]) => `${w}x${h}` === screenArg)
    : ALL;
  assert.ok(targets.length > 0, `unknown summary screen: ${screenArg}`);

  const usage = buildParityUsage();
  const { server, origin } = await startHarnessServer({
    fixtureOnly: true,
    boardParity: true,
    usageResponder: () => ({ body: { ok: true, tab: { build: { usage } } } }),
  });
  const pw = await loadPlaywright();
  const browser = await pw.chromium.launch({ executablePath: chromiumExecutable(), headless: true });
  try {
    for (const [w, h] of targets) {
      const touch = TOUCH.has(w);
      const ctx = await createGuardedContext(browser, origin, {
        viewport: { width: w, height: h }, colorScheme: 'dark', reducedMotion: 'reduce', hasTouch: touch, isMobile: touch, deviceScaleFactor: 1,
      });
      await ctx.addInitScript(frozenClockScript());
      const page = await ctx.newPage();
      const diag = attachPageDiagnostics(page);
      await page.goto(`${origin}/usage?${fixtureQuery}`, { waitUntil: 'load' });
      await page.locator('html[data-ready="1"]').waitFor();
      await page.evaluate(() => document.fonts.ready);
      // Verify live touch state and bar height at the exact nominal screen size first.
      const pre = await page.evaluate(() => ({
        touch: document.querySelector('[data-page-root]')?.hasAttribute('data-touch'),
        barH: Math.round(document.querySelector('.utb')?.getBoundingClientRect().height || 0),
        vpH: Math.ceil(document.querySelector('[data-page-root]')?.getBoundingClientRect().height || 0),
      }));
      assert.equal(pre.touch, touch, `${w}x${h}: data-touch mismatch`);
      assert.equal(pre.barH, 40, `${w}x${h}: live bar height ${pre.barH}`);
      const root = page.locator('[data-page-root]').first();
      const refFile = `${w}x${h}`;
      assert.equal(await root.locator('[data-focus-id="tab-usage"]').getAttribute('aria-label'), 'Usage, 41%');
      assert.equal(await root.locator('[data-focus-id="tab-usage"] .cnt').textContent(), '41%');
      const panels = root.locator('[data-check-pair="usage-api"]');
      const agy = panels.locator('[data-api-provider="agy"]');
      assert.match(await panels.locator('[data-api-value]').innerText(), /≈ \$910\s+this week/);
      assert.match(await agy.innerText(), /Antigravity\s+≈ \$146/);
      assert.equal(await panels.locator('.pj-b[data-token-provider="agy"]').count(), usage.by_project.length);
      assert.equal(await panels.locator('[data-agy-not-measured]').count(), 0);
      assert.equal(await panels.locator('.pj-b[data-token-provider="agy"] .pj-p').first().innerText(), '32%');
      const projects = panels.locator('[data-by-project]');
      assert.deepEqual(await projects.locator('[data-row-kind="seat"] .pj-n > :first-child').allTextContents(),
        ['Analysts', 'Leads', 'Director']);
      assert.deepEqual(await projects.locator('[data-row-kind="seat"] .pj-tag').allTextContents(),
        ['seat', 'seat', 'seat']);
      assert.equal(await projects.locator('[data-row-kind="unattributed"] .pj-n').innerText(), 'Unattributed');
      assert.equal(await projects.locator('[data-by-project-note]').innerText(),
        'Workers count toward the seat that dispatched them. Seat rows are not counted in projects.');
      const basisText = await panels.locator('#usage-api-estimate-basis').innerText();
      assert.equal(basisText, 'Estimates use measured tokens and pinned API list prices; they are not billing totals.');
      assert.doesNotMatch(basisText, /nothing extra is billed/i);
      // The sample measures no Antigravity cache hit: only Claude and Codex rows, and no Antigravity summary entry.
      assert.deepEqual(await root.locator('[data-usage-cache] .uch-c-row').evaluateAll(rows => rows.map(r => r.dataset.cacheProvider)),
        ['claude', 'codex']);
      assert.equal(await root.locator('[data-usage-summary]').innerText(), 'Claude 84% cache hit · Codex not measured');
      const chartHeading = root.locator('[data-usage-chart] .panel-hd .hd-l');
      assert.match(await chartHeading.innerText(), new RegExp('China time$'));
      assert.equal(await root.locator('[data-usage-chart] .panel-hd a').count(), 0);
      assert.equal(await agy.locator('[data-api-prov-note]').innerText(), 'Cache writes are not split out by Antigravity; counted at standard input rates.');
      assert.deepEqual(diag.pageErrors, [], `${refFile} pageErrors`);
      assert.deepEqual(diag.consoleErrors, [], `${refFile} consoleErrors`);
      await ctx.close();
    }
  } finally {
    await browser.close();
    server.closeAllConnections?.();
    server.close();
  }
}

async function runAbsentState() {
  const index = JSON.parse(readFileSync(join(FIXTURES_DIR, 'index.json'), 'utf8'));
  const frames = index.frames.filter(f => f.page === 'state' && f.state === 'usage-absent');
  assert.equal(frames.length, 2, 'expected 2 usage-absent state frames');
  const { usage: fixture } = JSON.parse(readFileSync(join(FIXTURES_DIR, 'fixtures.json'), 'utf8'));
  const usage = buildParityUsage(fixture.absent, { keepForecastRates: true });
  const { server, origin } = await startHarnessServer({
    fixtureOnly: true,
    boardParity: true,
    usageResponder: () => ({ body: { ok: true, tab: { build: { usage } } } }),
  });
  const pw = await loadPlaywright();
  const browser = await pw.chromium.launch({ executablePath: chromiumExecutable(), headless: true });
  try {
    for (const frame of frames) {
      const [w, h] = frame.screen;
      const touch = TOUCH.has(w);
      const ctx = await createGuardedContext(browser, origin, {
        viewport: { width: w, height: h }, colorScheme: 'dark', reducedMotion: 'reduce', hasTouch: touch, isMobile: touch, deviceScaleFactor: 1,
      });
      await ctx.addInitScript(frozenClockScript());
      const page = await ctx.newPage();
      const diag = attachPageDiagnostics(page);
      await page.goto(`${origin}/usage?${fixtureQuery}`, { waitUntil: 'load' });
      await page.locator('html[data-ready="1"]').waitFor();
      await page.evaluate(() => document.fonts.ready);
      const root = page.locator('[data-page-root]').first();
      for (const provider of ['codex', 'agy']) {
        assert.match(await root.locator(`[data-api-provider="${provider}"]`).innerText(), /not measured/);
      }
      assert.equal(await root.locator('[data-by-project-empty]').count(), 1);
      assert.equal(await root.locator('[data-by-project] [data-agy-not-measured]').count(), 0);
      assert.equal(await root.locator('[data-top-worktrees]').count(), 0);
      assert.deepEqual(diag.pageErrors, [], `${frame.file} pageErrors`);
      assert.deepEqual(diag.consoleErrors, [], `${frame.file} consoleErrors`);
      await ctx.close();
    }
  } finally {
    await browser.close();
    server.closeAllConnections?.();
    server.close();
  }
}

const cmd = process.argv[2] || '';
if (cmd === 'behavior') await runBehavior();
else if (cmd === 'cases') await runCases();
else if (cmd === 'widths') await runWidths();
else if (cmd === 'responsive-pricing') await runResponsivePricing();
else if (cmd === 'slow-paint') await runSlowPaint();
else if (cmd === 'screens') await runScreens(process.argv[3] || '');
else if (cmd === 'nav') await runLegacyNavigation();
else if (cmd === 'summary') await runUsageSummary(process.argv[3] || '');
else if (cmd === 'absent-state') await runAbsentState();
else if (cmd === 'd97') await runD97();
else {
  console.error('usage: node tests/ui/usage.mjs <behavior|cases|widths|slow-paint|screens|nav|d97|summary [WxH]|absent-state>');
  process.exit(2);
}
