import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { readFileSync, writeFileSync } from 'node:fs';
import { createServer } from 'node:http';
import { extname, join, resolve } from 'node:path';
import {
  HERE, REPO_ROOT, STATIC_DIR, FIXTURES_DIR, FIXTURE_VERSION, FIXTURE_CLOCK, attachPageDiagnostics,
  chromiumExecutable, createGuardedContext, frozenClockScript, isRegularFile,
  assertInformativeTooltips, loadPlaywright, requireFixtureOptIn, waitForPageReady,
} from './harness.mjs';
import { ASSERTED, layoutProbes } from './s0.mjs';

const INDEX = JSON.parse(readFileSync(join(FIXTURES_DIR, 'index.json'), 'utf8'));

const SCREENS = [
  [3440, 1440], [2560, 1440], [1920, 1080], [1440, 900], [1024, 768],
  [768, 1024], [750, 665], [411, 793], [390, 844],
];
const TOUCH_WIDTHS = new Set([768, 750, 411, 390]);
const FIXTURE = '?fixture=' + FIXTURE_VERSION;
const ROUTES = {
  browser: '/browser', files: '/files', passwords: '/passwords/sign-ins',
  phone: '/phone/device', missing: '/missing',
};
const VAULT_ROUTE = '/passwords/vault';
const MIME = {
  '.css': 'text/css; charset=utf-8', '.js': 'text/javascript; charset=utf-8',
  '.svg': 'image/svg+xml', '.woff2': 'font/woff2', '.png': 'image/png',
};
const SENTINEL = 'Filed <&".txt';
const APOSTROPHE_FILE = "owner's notes.txt";
const EVIDENCE_PARTS = ['evidence', 'fixture-project', 'fixture-task', 'Findings <review>.md'];
const EVIDENCE_PATH = '/files/evidence/' + EVIDENCE_PARTS.slice(1).map(encodeURIComponent).join('/');
const EVIDENCE_ID = '1'.repeat(32);
const EVIDENCE_FOLDERS = ['2', '3', '4'].map(digit => digit.repeat(32));
const EVIDENCE_TEXT = '# Review notes: [REDACTED]\n\n\nLiteral <img src="/unexpected"> in the report.';
const CONNECTED_AT = Date.parse('2026-12-03T15:58:00+08:00');
const PHONE_CONNECTED_AT = Date.parse('2026-12-03T16:02:00+08:00');
const PHONE_RFB = { cover: [57, 110], inner: [150, 133] };
const REFERENCE_DOWNLOADS = [
  ['release-notes-5.0.145.pdf', 212000, '2026-12-03T15:50:00+08:00'],
  ['phone-cover-411.png', 1400000, '2026-12-03T14:22:00+08:00'],
  ['layout-check-summary.json', 9000, '2026-12-03T13:05:00+08:00'],
  ['agent-map-v11.2-frozen.html', 133000, '2026-12-01T21:40:00+08:00'],
  ...Array.from({ length: 10 }, (_, index) => [
    'earlier-download-' + index + '.txt', 5, '2026-12-01T11:00:00+08:00',
  ]),
].map(([name, size, completed_at]) => ({ name, size, completed_at, state: 'complete' }));
const alignSource = readFileSync(join(HERE, 'align-check.mjs'), 'utf8');
const sweepStart = alignSource.indexOf('const SWEEP = ') + 'const SWEEP = '.length;
const sweepEnd = alignSource.indexOf('\n};', sweepStart) + 2;
const sweep = Function('return (' + alignSource.slice(sweepStart, sweepEnd) + ')')();
const boxesStart = alignSource.indexOf('async function readBoxes(');
const boxesEnd = alignSource.indexOf('\nexport async function alignmentCheck', boxesStart);
const readBoxes = Function('return (' + alignSource.slice(boxesStart, boxesEnd).trim() + ')')();

async function guardedLayout(context, page, [width, height], mode) {
  await page.evaluate(({ width, mode }) => {
    document.documentElement.id = 'app';
    document.body.dataset.frame = 'V.' + width + '.' + mode;
    document.querySelector('[data-page-root]').dataset.w = width;
  }, { width, mode });
  const probes = layoutProbes();
  const layout = await page.evaluate(`(${probes})({ rootSel: '#app', compact: true, VPH: {${width}: ${height}} })`);
  assert.equal(layout.n.frames, 1);
  assert.deepEqual(layout.faults, []);
  const tags = await page.evaluate(sweep, { mode: 'tag' });
  const cdp = await context.newCDPSession(page);
  let geometry;
  try {
    await cdp.send('DOM.enable');
    await cdp.send('CSS.enable');
    const { root } = await cdp.send('DOM.getDocument', { depth: 0 });
    geometry = await readBoxes(cdp, root, tags);
  } finally {
    await cdp.detach();
  }
  const aligned = await page.evaluate(sweep, { ...geometry, tol: 0.5 });
  assert.ok(aligned.rows.length > 0, mode + ' contained no measurable controls');
  assert.deepEqual(aligned.faults, []);
}

function render(route) {
  const driver = `
import json, sys
sys.path.insert(0, ${JSON.stringify(join(REPO_ROOT, 'kit', 'lib'))})
from om_browser_ui import server, web
assets = server.Assets()
route = ${JSON.stringify(route)}
page = server.RENOVATION_ROUTES.get(route, server.NOT_FOUND_PAGE)
csrf = '' if page == server.NOT_FOUND_PAGE else 'fixture-csrf'
html = assets.page(page, csrf, 'fixture@example.com', missing=route).decode()
csp = dict(web.security_headers({'origin': ''}))['Content-Security-Policy']
print(json.dumps({'html': html, 'csp': csp, 'prefix': assets.prefix}))
`;
  return JSON.parse(execFileSync('python3', ['-I', '-c', driver], { encoding: 'utf8' }));
}

async function startServer(route, mode) {
  const page = render(route === FILE_ARRIVED_ROUTE ? ROUTES.files : route);
  const browserActionsFixture = mode === 'browser-actions';
  const vaultPage = browserActionsFixture ? render(VAULT_ROUTE) : null;
  const browserStatesFixture = mode === 'browser-states';
  const passwordsTables = mode === 'password-tables';
  const passwordsStatesFixture = mode === 'passwords-states' || mode === 'vault-state';
  const { needsYou, system } = JSON.parse(readFileSync(join(FIXTURES_DIR, 'fixtures.json'), 'utf8'));
  const phoneSamples = system.links.fold.samples.slice(-150);
  const phoneLink = {
    started_ms: FIXTURE_CLOCK.epochMs - phoneSamples.length * 2000,
    observed_ms: FIXTURE_CLOCK.epochMs,
    samples: phoneSamples.map((rtt_ms, index) => ({
      at_ms: FIXTURE_CLOCK.epochMs - (phoneSamples.length - 1 - index) * 2000, rtt_ms,
    })),
  };
  const waits = passwordsStatesFixture ? [{
    request_id: 'fixture-wait', kind: 'code', state: 'pending', service_label: 'GitHub',
    account_label: 'github.com · enter the 6-digit code', task_label: 'Scout is waiting at the sign-in page.',
    created_at: '2026-12-03T15:58:00+08:00',
    expires_at: '2026-12-03T16:11:00+08:00',
  }] : (mode.startsWith('password') || browserActionsFixture || browserStatesFixture) ? [{
    request_id: 'fixture-wait', kind: 'code', state: 'pending', service_label: 'GitHub',
    account_label: SENTINEL, task_label: 'Fixture sign-in',
  }] : [];
  if (mode === 'password-fidelity') {
    waits.length = 0;
    for (const service of ['Code review', 'Registry', 'Build service']) {
      waits.push({ request_id: 'fixture-' + service, kind: 'code', state: 'pending',
        service_label: service, account_label: 'Fixture account', task_label: 'Fixture sign-in' });
    }
  }
  if (browserActionsFixture || browserStatesFixture) {
    waits.push({ request_id: 'fixture-approval', kind: 'approval', state: 'pending', service_label: 'OS' });
  }
  const baseAccounts = [
    { id: '00000000-0000-4000-8000-000000000001', label: 'github.com / j3w1',
      path: '/fixture/github/', username: 'j3w1', origins: ['https://github.com'], default: 'fixture-entry-one',
      totp: { has_seed: true, auto: false },
      last_use: { at: '2026-12-03T15:42:00+08:00' } },
    { id: '00000000-0000-4000-8000-000000000002', label: 'dev.example.com / owner',
      path: '/fixture/dev/', username: 'owner', origins: ['https://github.com'], default: 'fixture-entry-two' },
  ];
  const accounts = passwordsStatesFixture
    ? [
        ...baseAccounts,
        ...Array.from({ length: 17 }, (_, i) => ({
          id: '00000000-0000-4000-8000-' + String(i + 3).padStart(12, '0'),
          label: 'account-' + (i + 3) + '.example / owner',
          path: '/fixture/account-' + (i + 3) + '/', username: 'owner',
          origins: ['https://account-' + (i + 3) + '.example'], default: 'fixture-entry-' + (i + 3),
        })),
      ]
    : (browserActionsFixture || browserStatesFixture || passwordsTables || mode === 'password-poll') ? baseAccounts : [];
  const proposals = passwordsStatesFixture ? [{
    id: 'p0000000000000001', account_id: baseAccounts[0].id, state: 'pending',
    created_at: '2026-12-03T15:48:00+08:00',
  }] : [];
  const offers = passwordsStatesFixture
    ? Array.from({ length: 4 }, (_, i) => ({
        offer_id: 'fixture-offer-' + i, state: 'open', frame_origin: 'https://github.com',
        username: 'j3w1', since: '2026-12-03T15:42:00+08:00', update: [],
      }))
    : passwordsTables ? [{
        offer_id: 'fixture-offer', state: 'open', frame_origin: 'https://github.com',
        username: 'j3w1', since: '2026-12-03T15:42:00+08:00', update: [],
      }] : [];
  const certTabs = passwordsStatesFixture ? [{
    tab: 'fixture-cert-tab', host: 'internal.dev.example.com', error: 'ERR_CERT_AUTHORITY_INVALID',
    sha256: '0'.repeat(64), private: true,
  }] : [];
  const control = {
    mode: 'agents', epoch: 1,
    activity: { who: 'Scout', what: browserStatesFixture ? 'reading a page for #750 (One top-bar style)' : 'reading a fixture page' },
    waiting: [], requests: [],
  };
  let stopControlAvailable = true;
  let workboardReachable = true;
  const status = {
    status: { control },
    owner_has_control: false,
    get stop_control() { return { available: stopControlAvailable, stopped: control.mode === 'stopped' }; },
  };
  const openedAt = FIXTURE_CLOCK.epochMs / 1000 - 3600;
  const api = {
    '/api/om?view=now': { board: {
      agents: [
        ...Array.from({ length: 8 }, () => ({ status: 'working' })),
        { id: 'director', status: 'working' },
        { id: 'store:fixture', status: 'working' },
      ],
      build: [{ needs_you: {
        coverage: 'complete',
        cards: needsYou.cards.map(row => ({ kind: 'decision', title: row.title, from: row.plan, opened_at: openedAt })),
        posts: needsYou.posts,
      } }],
    } },
    '/api/auth/waits': { waits },
    '/api/pm/tree': { tree: {
      accounts: mode === 'password-poll' ? [] : accounts,
      proposals,
      fetched_at: '2026-12-03T16:15:00+08:00',
      source: { generation: 1 },
    } },
    '/api/pm/offers': { offers },
    '/api/pm/cert/tabs': { tabs: certTabs },
    '/api/pm/cert/list': { records: [] },
    '/api/pm/pending': { proposals: proposals.length },
    '/api/pm/proposal': {
      proposal: {
        id: 'p0000000000000001', state: 'pending',
        account: { id: baseAccounts[0].id, label: baseAccounts[0].label, site: 'github.com', username: 'j3w1' },
        expires_at: '2026-12-03T16:48:00+08:00',
      },
      old: { entry: 'fixture-entry-one', value: 'fixture-old' },
      new: { entry: 'fixture-entry-two', value: 'fixture-new' },
    },
    '/api/pm/audit': { entries: [] },
    '/api/pm/code': { code: '482175', remaining: 22, period: 30 },
    '/api/pm/value': { field: 'PASSWORD', value: 'fixture-password', entry: null, default: true },
    '/api/status': status,
    '/api/fill/tabs': { tabs: (browserActionsFixture || browserStatesFixture) ? [{ tab: 'fixture-tab', active: true, origin: 'https://github.com' }] : [] },
  };
  let downloads = [SENTINEL, APOSTROPHE_FILE, 'Third.txt', 'Fourth.txt', 'Fifth.txt'];
  let held = null;
  const uploads = [], saves = [], signIns = [], controls = [];
  function send(res, status, type, body, extra = {}) {
    res.writeHead(status, { 'Content-Type': type, 'Cache-Control': 'no-store', ...extra });
    res.end(body);
  }
  const server = createServer(async (req, res) => {
    const url = new URL(req.url, 'http://127.0.0.1');
    if (held?.matches(url)) {
      const wait = held;
      if (!wait.all) held = null;
      wait.started();
      await wait.promise;
    }
    if (url.pathname === route || (route === ROUTES.files && (url.pathname === EVIDENCE_PATH || url.pathname === FILE_ARRIVED_ROUTE))) {
      const gate = requireFixtureOptIn(req.url, process.env);
      if (!gate.allowed) return send(res, gate.status, 'text/plain', gate.error);
      return send(res, route === ROUTES.missing ? 404 : 200, 'text/html; charset=utf-8', page.html, {
        'Content-Security-Policy': page.csp,
      });
    }
    // The production link carries a clean URL. Only the trusted local action
    // fixture serves this second document.
    if (vaultPage && url.pathname === VAULT_ROUTE && requireFixtureOptIn(VAULT_ROUTE + FIXTURE, process.env).allowed) {
      return send(res, 200, 'text/html; charset=utf-8', vaultPage.html, { 'Content-Security-Policy': vaultPage.csp });
    }
    if (url.pathname.startsWith(page.prefix + 'app/')) {
      const path = resolve(STATIC_DIR, url.pathname.slice(page.prefix.length + 4));
      if (path.startsWith(STATIC_DIR + '/') && isRegularFile(path) && MIME[extname(path)]) {
        return send(res, 200, MIME[extname(path)], readFileSync(path));
      }
    }
    if (url.pathname.startsWith(page.prefix + 'novnc/')) {
      const vendor = join(REPO_ROOT, 'kit', 'browser', 'ui', 'vendor', 'novnc');
      const path = resolve(vendor, url.pathname.slice(page.prefix.length + 'novnc/'.length));
      if (path.startsWith(vendor + '/') && isRegularFile(path) && MIME[extname(path)]) {
        return send(res, 200, MIME[extname(path)], readFileSync(path));
      }
    }
    const reply = payload => send(res, 200, 'application/json', JSON.stringify({ ok: true, ...payload }));
    if (route === ROUTES.phone && url.pathname === '/api/phone' && req.method === 'POST') {
      const parts = [];
      for await (const part of req) parts.push(part);
      const { action } = JSON.parse(Buffer.concat(parts).toString());
      if (action === 'list') return reply({ phones: mode === 'phone-first-paint' ? []
        : [{ name: 'dev phone', platform: 'Android 15' }, { name: 'phone' }] });
      if (action === 'quality') return reply({ quality: 'mq', version: 0 });
      if (action === 'frame') {
        const [width, height] = req.headers['x-fixture-phone-shape'] === 'inner' ? PHONE_RFB.inner : PHONE_RFB.cover;
        return reply({
          status: 'ready', mode: 'agents', control_version: 1, route: 'vnc', agent_label: 'Scout',
          vnc_profile: 'mq', vnc_effective_quality: 'mq', phone_link: phoneLink,
          frame: { stream: true, stream_id: 'a'.repeat(16), width, height, epoch: 1 },
        });
      }
      if (action === 'paint' || action === 'close') return reply({ done: true });
    }
    if (url.pathname === '/api/files' && req.method === 'GET') {
      if (mode === 'files-evidence') return reply({
        downloads: REFERENCE_DOWNLOADS,
        folder: '/fixture/downloads', free_bytes: 18 * 1024 ** 3,
      });
      return reply({
        downloads: downloads.map((name, index) => ({
          name, state: 'complete', size: 300 + index,
          completed_at: new Date(Date.UTC(2026, 11, 3, 7, 50 - index)).toISOString(),
        })),
        folder: '/fixture/downloads', free_bytes: 18 * 1024 ** 3,
      });
    }
    if (url.pathname.startsWith('/files/download/')) {
      const name = decodeURIComponent(url.pathname.slice('/files/download/'.length));
      saves.push(name);
      if (!downloads.includes(name)) return send(res, 404, 'text/plain', 'Not found');
      return send(res, 200, 'application/octet-stream', 'fixture file', {
        'Content-Disposition': 'attachment; filename="fixture.txt"',
      });
    }
    if (url.pathname === '/api/evidence') {
      if (mode === 'file-arrived') {
        const arrivedAt = Date.parse('2026-12-03T15:36:00+08:00');
        const sibling = ['evidence', 'os', 'other-task', 'report.md'];
        const report = ['reports', 'summary.md'];
        const earlier = Array.from({ length: 38 }, (_, i) => {
          const parts = FILE_ARRIVED_PARTS.slice(0, -1).concat(`note-${i}.md`);
          return { id: (i + 5).toString(16).padStart(32, '0'), name: parts.at(-1), label: parts.join('/'),
            parts, folder_ids: FILE_ARRIVED_FOLDERS, size: 42, kind: 'evidence', recency: i + 2, modified_ms: arrivedAt };
        });
        return reply({
          files: [{ id: FILE_ARRIVED_ID, name: FILE_ARRIVED_PARTS.at(-1), label: FILE_ARRIVED_PARTS.join('/'),
            parts: FILE_ARRIVED_PARTS, folder_ids: FILE_ARRIVED_FOLDERS, size: 6144, kind: 'evidence',
            recency: 40, bookmark: true, modified_ms: arrivedAt },
          { id: '1'.repeat(32), name: sibling.at(-1), label: sibling.join('/'), parts: sibling,
            folder_ids: FILE_ARRIVED_FOLDERS.slice(0, 2).concat('8'.repeat(32)), size: 42, kind: 'evidence', recency: 1 },
          { id: '2'.repeat(32), name: report.at(-1), label: report.join('/'), parts: report,
            folder_ids: ['9'.repeat(32)], size: 42, kind: 'report', recency: 0 }, ...earlier],
          total: 41, shown: 41, truncated: false, unreadable: 0, summary: '41 files',
        });
      }
      return reply({
        files: [{ id: EVIDENCE_ID, name: EVIDENCE_PARTS.at(-1), label: EVIDENCE_PARTS.join('/'),
          parts: EVIDENCE_PARTS, folder_ids: EVIDENCE_FOLDERS, size: Buffer.byteLength(EVIDENCE_TEXT), kind: 'evidence', recency: 0, bookmark: true, modified_ms: CONNECTED_AT }],
        folders: Object.fromEntries(EVIDENCE_FOLDERS.map(id => [id, { total: 1, recency: 0, folders: 1, modified_ms: CONNECTED_AT }])),
        groups: [{ id: EVIDENCE_FOLDERS[1], name: EVIDENCE_PARTS.slice(0, 2).join('/'), parts: EVIDENCE_PARTS.slice(0, 2), total: 1, shown: 1 }],
        total: 1, shown: 1, truncated: false, unreadable: 0, summary: '1 file',
      });
    }
    if (url.pathname === '/api/evidence/file' && url.search === '?id=' + encodeURIComponent(FILE_ARRIVED_ID)) {
      return reply({ id: FILE_ARRIVED_ID, name: 'PLAN-SO-FAR-v15.md', label: FILE_ARRIVED_ID,
        parts: FILE_ARRIVED_PARTS, text: FILE_ARRIVED_TEXT, truncated: false });
    }
    if (url.pathname === '/api/evidence/file' && url.search === '?id=' + EVIDENCE_ID) {
      return reply({ id: EVIDENCE_ID, name: EVIDENCE_PARTS.at(-1), label: EVIDENCE_PARTS.join('/'),
        parts: EVIDENCE_PARTS, text: EVIDENCE_TEXT, truncated: false });
    }
    if (url.pathname === '/api/files/upload' && req.method === 'POST') {
      const body = [];
      for await (const piece of req) body.push(piece);
      const name = decodeURIComponent(req.headers['x-om-filename']);
      uploads.push({ name, body: Buffer.concat(body).toString(), csrf: req.headers['x-om-csrf'] });
      downloads = [name, ...downloads];
      return reply({ complete: true, name });
    }
    if (url.pathname === '/api/auth/submit' && req.method === 'POST') {
      const parts = [];
      for await (const part of req) parts.push(part);
      const payload = JSON.parse(Buffer.concat(parts).toString());
      signIns.push({ ...payload, csrf: req.headers['x-om-csrf'] });
      return reply({ result: { state: 'accepted' } });
    }
    if (req.method === 'POST' && ['/api/control/stop', '/api/control/resume'].includes(url.pathname)) {
      if (req.headers['x-om-csrf'] !== 'fixture-csrf') return send(res, 403, 'text/plain', 'Forbidden');
      const action = url.pathname.slice('/api/control/'.length);
      controls.push(action);
      control.mode = action === 'stop' ? 'stopped' : 'agents';
      control.epoch++;
      return reply(status);
    }
    if (url.pathname === '/api/om' && !workboardReachable) {
      return send(res, 503, 'application/json', '{"ok":false}');
    }
    const payload = api[url.pathname + url.search] ?? api[url.pathname];
    if (payload) return reply(payload);
    send(res, 404, 'text/plain', 'Not found');
  });
  await new Promise((done, fail) => { server.once('error', fail); server.listen(0, '127.0.0.1', done); });
  const base = 'http://127.0.0.1:' + server.address().port;
  return {
    base, uploads, saves, signIns, controls,
    close: () => new Promise(done => {
      server.closeAllConnections?.();
      server.close(done);
    }),
    setStopControlAvailable(available) { stopControlAvailable = available; },
    setWorkboardReachable(reachable) { workboardReachable = reachable; },
    showAccounts(visible) {
      api['/api/pm/tree'].tree.accounts = visible ? accounts : [];
    },
    hold(matches, { all = false } = {}) {
      let release, started;
      const requested = new Promise(done => { started = done; });
      const promise = new Promise(done => { release = done; });
      const wait = { matches, started, promise, all };
      held = wait;
      return { requested, release() { if (held === wait) held = null; release(); } };
    },
  };
}

const FILE_ARRIVED_ROUTE = '/files/evidence/os/analysts/dev-renovation/PLAN-SO-FAR-v15.md';
const FILE_ARRIVED_PARTS = ['evidence', 'os', 'analysts', 'dev-renovation', 'PLAN-SO-FAR-v15.md'];
const FILE_ARRIVED_ID = 'a'.repeat(32);
const FILE_ARRIVED_FOLDERS = ['b', 'c', 'd', 'e'].map(ch => ch.repeat(32));
const FILE_ARRIVED_TEXT = [
  'Plan so far · dev-renovation · v15',
  'dev-renovation Analyst · Ready for your final check · 1 question',
  ' ',
  'Needs you',
  '1. Plainer words on the site. The Designer found 27 in-house words still on screen.',
  ' ',
  'This turn',
  'Mockups v3.1.1 are published.',
].join('\n');
const FILE_ARRIVED_SCREENS = [[411, 793], [1440, 900]];


const VAULT_STATE_SCREENS = [[411, 793], [1440, 900]];

async function measurePlatformFont(context, page) {
  const probe = 'data-layout-font-probe';
  const found = await page.evaluate(attribute => {
    const fragment = document.querySelector('[data-page-root] > .page');
    if (!fragment) return false;
    const text = document.createTreeWalker(fragment, NodeFilter.SHOW_TEXT);
    const range = document.createRange();
    for (let node = text.nextNode(); node; node = text.nextNode()) {
      const owner = node.parentElement;
      if (!node.textContent.trim() || owner.closest('.utb, script, style, .vh, .visually-hidden')) continue;
      if (!owner.checkVisibility({ opacityProperty: true, visibilityProperty: true, contentVisibilityAuto: true })) continue;
      range.selectNodeContents(node);
      const visible = [...range.getClientRects()].some(box => {
        const left = Math.max(0, box.left), top = Math.max(0, box.top);
        const right = Math.min(innerWidth, box.right), bottom = Math.min(innerHeight, box.bottom);
        if (right - left <= 1 || bottom - top <= 1) return false;
        const hit = document.elementFromPoint((left + right) / 2, (top + bottom) / 2);
        return hit && owner.contains(hit);
      });
      if (!visible) continue;
      owner.setAttribute(attribute, '');
      return true;
    }
    return false;
  }, probe);
  if (!found) return 'unknown';
  const cdp = await context.newCDPSession(page);
  try {
    await cdp.send('DOM.enable');
    await cdp.send('CSS.enable');
    const { root } = await cdp.send('DOM.getDocument');
    const { nodeId } = await cdp.send('DOM.querySelector', { nodeId: root.nodeId, selector: `[${probe}]` });
    const { fonts } = nodeId ? await cdp.send('CSS.getPlatformFontsForNode', { nodeId }) : { fonts: [] };
    return fonts.sort((a, b) => b.glyphCount - a.glyphCount)[0]?.familyName || 'unknown';
  } finally {
    await cdp.detach();
    await page.evaluate(attribute => document.querySelector(`[${attribute}]`)?.removeAttribute(attribute), probe);
  }
}

async function checkSurfaceStates(browser, fixture, route, target, screens) {
  const isState = target.startsWith('state-');
  for (const [screenW, screenH] of screens) {
    const file = target + '-' + screenW + 'x' + screenH + '.png';
    const meta = INDEX.frames.find(frame => frame.file === file);
    assert.ok(meta, 'missing viewport for ' + file);
    const { context, page, diagnostics } = await open(browser, fixture, route, isState ? meta.size : meta.screen, {
      touchOverride: TOUCH_WIDTHS.has(screenW),
    });
    try {
      if (target === 'state-file-arrived') {
        const landed = page.locator('.panel-ev-file[data-arrived]');
        await landed.waitFor();
        assert.equal(await page.locator('[data-folder-id="' + '8'.repeat(32) + '"] button').first().getAttribute('aria-expanded'), 'false');
        assert.equal(await page.locator('#evidence-tree details', { hasText: 'reports' }).first().getAttribute('open'), null);
        assert.ok(await landed.evaluate(node => {
          const bounds = node.getBoundingClientRect();
          return bounds.top >= 0 && bounds.bottom <= window.innerHeight;
        }), 'the deep-linked file is scrolled into the viewport');
        await page.waitForFunction(text => document.querySelector('#evidence-preview-body')?.textContent === text, FILE_ARRIVED_TEXT);
      } else if (target === 'state-vault') {
        await page.getByRole('tab', { name: /^Vault,/ }).click();
        await page.locator('#accounts').getByRole('link', { name: 'github.com / j3w1', exact: true }).waitFor();
        const vaultHead = await page.locator('#accounts-section > .panel > .panel-hd').first().evaluate(hd => ({
          summary: hd.querySelector('#accounts-summary[data-vault-summary]')?.textContent || '',
          text: hd.textContent || '',
          separateSummary: Boolean(document.querySelector('#accounts-section > #accounts-summary')),
        }));
        assert.equal(vaultHead.separateSummary, false, 'Vault summary is inside Accounts header, not above the panel');
        assert.equal(vaultHead.summary, '19 vault items · 1 folder · sync to Infisical on for 0');
        assert.ok(!/\b19 of 19\b/.test(vaultHead.text), 'Vault header omits N of N count');
        if (screenW >= 900) {
          await page.locator('#detail-title').waitFor({ state: 'visible' });
          assert.ok((await page.locator('#detail-title').textContent()).includes('github.com / j3w1'),
            'Vault opens with the first account selected at desktop width');
          assert.equal(await page.locator('#detail-title use[href="#ic-key"]').count(), 0);
        } else {
          assert.equal(await page.locator('#detail-title').count(), 0,
            'Vault does not auto-open account detail at compact width');
        }
      }
      if (isState) await assertInformativeTooltips(page);
      const font = await measurePlatformFont(context, page);
      assert.equal(font, INDEX.font.used, file + ' rendered with wrong font: ' + font);
      if (target === 'phone') {
        const box = await page.locator('.phone-screen').boundingBox();
        const canvas = await page.locator('.phone-stream canvas').boundingBox();
        assert.ok(box && canvas, 'Phone picture is visible');
        assert.ok(canvas.x >= box.x && canvas.y >= box.y && canvas.x + canvas.width <= box.x + box.width + 0.5
          && canvas.y + canvas.height <= box.y + box.height + 0.5, 'fitted canvas stays inside the picture border');
        const [pictureW, pictureH] = PHONE_RFB[screenW >= 600 && screenW < 900 ? 'inner' : 'cover'];
        assert.ok(Math.abs(canvas.width - canvas.height * pictureW / pictureH) <= 1,
          'fitted canvas preserves the picture aspect ratio');
        assert.equal(await page.locator('.phone-pick .phone-reconnect').count(), 0, 'no extra Reconnect button in Phone subbar');
      }
      assert.deepEqual(diagnostics.all(), []);
    } finally {
      await context.close();
    }
  }
}

async function browserStates(browser, fixture) {
  for (const target of ['state-browser-takeover', 'state-browser-takeover-quickfill']) {
    for (const [screenW, screenH] of [[411, 793], [750, 665]]) {
      const file = target + '-' + screenW + 'x' + screenH + '.png';
      const meta = INDEX.frames.find(f => f.file === file);
      assert.ok(meta, 'missing index.json entry for ' + file);
      const [viewW, viewH] = meta.size;
      const touch = TOUCH_WIDTHS.has(screenW);
      const { context, page, diagnostics } = await open(browser, fixture, ROUTES.browser, [viewW, viewH], { touchOverride: touch });
      try {
        assert.equal(await page.locator('#takeover-overlay').isHidden(), true, file + ' takeover starts closed');
        assert.equal(await page.locator('#passwords-drawer').isHidden(), true, file + ' quickfill starts closed');
        await page.locator('#takeover').click();
        const dlg = page.getByRole('alertdialog', { name: 'Take over the browser?' });
        await dlg.waitFor({ state: 'visible' });
        if (target === 'state-browser-takeover-quickfill') {
          await page.locator('#passwords-open').click();
          await page.getByRole('dialog', { name: 'Passwords · quick fill' }).getByRole('button', { name: /^Fill / }).first().waitFor();
        }
        const font = await measurePlatformFont(context, page);
        assert.equal(font, INDEX.font.used, file + ' rendered with wrong font: ' + font);
        const boxes = await page.evaluate(() => {
          const d = document.querySelector('#takeover-overlay .dlg').getBoundingClientRect();
          const bar = document.querySelector('[data-page-root] [data-topbar]').getBoundingClientRect();
          const pw = document.querySelector('#passwords-drawer');
          const p = pw && !pw.hidden ? pw.getBoundingClientRect() : null;
          return { barH: Math.round(bar.height), dlg: { top: d.top, bottom: d.bottom, left: d.left, right: d.right },
            pw: p ? { top: p.top, bottom: p.bottom, left: p.left, right: p.right } : null,
            vw: innerWidth, vh: innerHeight };
        });
        assert.equal(boxes.barH, meta.bar, file + ' top bar height');
        assert.ok(boxes.dlg.top >= boxes.barH && boxes.dlg.bottom <= boxes.vh + 1, file + ' takeover dialog clipped: ' + JSON.stringify(boxes));
        if (boxes.pw) {
          assert.ok(boxes.dlg.bottom <= boxes.pw.top + 1, file + ' takeover dialog overlaps quickfill sheet: ' + JSON.stringify(boxes));
          assert.deepEqual([boxes.pw.left, boxes.pw.right, boxes.pw.bottom], [0, boxes.vw, boxes.vh],
            file + ' quick fill meets both sides and the bottom');
        }
        assert.deepEqual(diagnostics.all(), []);
      } finally {
        await context.close();
      }
    }
  }
}

async function passwordsStates(browser, fixture) {
  for (const [screenW, screenH] of ASSERTED) {
    const file = 'passwords-' + screenW + 'x' + screenH + '.png';
    const meta = INDEX.frames.find(f => f.file === file);
    assert.ok(meta, 'missing index.json entry for ' + file);
    const touch = TOUCH_WIDTHS.has(screenW);
    const { context, page, diagnostics } = await open(browser, fixture, ROUTES.passwords, [screenW, screenH], { touchOverride: touch });
    try {
      assert.equal(await page.getByRole('button', { name: 'Stop agents' }).count(), 1, file + ' Stop button');
      assert.equal(await page.getByRole('button', { name: 'Control menu' }).count(), 1, file + ' Control menu');
      assert.equal(await page.getByRole('button', { name: 'More', exact: true }).count(), 1, file + ' shared More button present');
      assert.equal(await page.getByRole('link', { name: 'Agents · 10 working' }).count(), 1);
      assert.equal(await page.locator('.utb-inbox').getAttribute('data-inbox-count'), '5');
      const controlMenu = page.getByRole('button', { name: 'Control menu' });
      await controlMenu.press('Enter');
      const menu = page.getByRole('menu', { name: 'Control' });
      assert.equal(await menu.getByRole('menuitem', { name: 'Agents' }).getAttribute('href'), '/agents');
      await page.keyboard.press('ArrowDown');
      assert.equal(await menu.getByRole('menuitem', { name: 'Browser controls' }).evaluate(el => el === document.activeElement), true);
      await page.keyboard.press('Escape');
      assert.equal(await menu.count(), 0);
      assert.equal(await controlMenu.evaluate(el => el === document.activeElement), true);
      // Production Sign-ins shows only the waits heading, note, and cards (no Vault status panel or removal gate).
      assert.equal(await page.locator('#waits .pw-waits-note').isVisible(), true, file + ' Sign-ins note visible');
      const wait = page.getByRole('article', { name: /^Code wait: GitHub/ });
      assert.match(await wait.locator('.wt-when').textContent(), /^16:11/, file + ' deadline uses expires_at');
      assert.equal(await page.locator('[data-page-root] [title]').count(), 0, file + ' uses kit tooltips');
      assert.equal(await page.locator('#waits #notices').count(), 0, file + ' no notices inside Sign-ins');
      assert.equal(await page.getByText('Vault status', { exact: true }).count(), 0, file + ' no Vault status panel');
      assert.equal(await page.getByRole('button', { name: 'Remove account…' }).count(), 0, file + ' no removal gate on Sign-ins');
      assert.equal(await page.locator('#account-form input[name="confirm"]').count(), 0, file + ' removal gate starts closed');
      const font = await measurePlatformFont(context, page);
      assert.equal(font, INDEX.font.used, file + ' rendered with wrong font: ' + font);
      const barH = await page.evaluate(() => Math.round(document.querySelector('[data-page-root] [data-topbar]').getBoundingClientRect().height));
      assert.equal(barH, meta.bar, file + ' top bar height');
      // Vault (Accounts) holds the vault summary line (#notices) and the real typed-word removal gate in account detail.
      await page.getByRole('tab', { name: /^Vault,/ }).click();
      await page.locator('#accounts-section #notices').waitFor({ state: 'visible' });
      assert.match(await page.locator('#accounts-section #notices').textContent(), /Local store, generation 1, read 16:15/);
      await page.locator('#accounts').getByRole('link', { name: 'github.com / j3w1', exact: true }).click();
      const removeOpen = page.getByRole('button', { name: 'Remove account…' });
      await removeOpen.waitFor({ state: 'visible' });
      assert.equal(await page.locator('#account-form input[name="confirm"]').count(), 0, file + ' Vault gate closed before click');
      await removeOpen.click();
      const confirmInput = page.locator('#account-form input[name="confirm"]');
      const confirmSubmit = page.locator('#account-form button[type="submit"]');
      await confirmInput.waitFor({ state: 'visible' });
      if (screenW !== 390) {
        await confirmInput.scrollIntoViewIfNeeded();
        const bar = await page.locator('[data-topbar]').evaluate(el => {
          const { height, bottom } = el.getBoundingClientRect();
          return { height, bottom };
        });
        assert.equal(bar.height, meta.bar, file + ' scrolled bar height');
        assert.ok(bar.bottom <= 0, file + ' confirmation scrolls the entire bar offscreen');
      }
      assert.equal(await confirmSubmit.isDisabled(), true, file + ' submit disabled while empty');
      await confirmInput.fill('wrong-word');
      assert.equal(await confirmSubmit.isDisabled(), true, file + ' submit disabled for wrong word');
      await confirmInput.fill('/fixture/github/');
      assert.equal(await confirmSubmit.isDisabled(), false, file + ' submit enabled for exact path');
      await page.locator('#account-form').getByRole('button', { name: 'Cancel' }).click();
      assert.equal(await page.locator('#account-form input[name="confirm"]').count(), 0, file + ' Cancel closes gate');
      assert.deepEqual(diagnostics.all(), []);
    } finally {
      await context.close();
    }
  }
  await unavailableStop(browser, fixture, ROUTES.passwords);
}

async function unavailableStop(browser, fixture, route) {
  fixture.setStopControlAvailable(false);
  try {
    const { context, page } = await open(browser, fixture, route, [750, 665]);
    try {
      assert.equal(await page.getByRole('button', { name: 'Stop agents' }).isDisabled(), true);
      assert.equal(await page.getByRole('button', { name: 'Resume agents' }).count(), 0);
      assert.deepEqual(fixture.controls, []);
    } finally {
      await context.close();
    }
  } finally {
    fixture.setStopControlAvailable(true);
  }
}

async function sharedFreshness(browser, fixture) {
  const { context, page } = await open(browser, fixture, ROUTES.files, [1440, 900]);
  const read = () => page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
  const status = page.locator('.utb-status');
  try {
    fixture.setWorkboardReachable(false);
    const failedRead = fixture.hold(url => url.pathname === '/api/om');
    try {
      await read();
      await failedRead.requested;
      assert.equal(await status.getAttribute('aria-busy'), 'true');
      assert.equal((await status.textContent()).trim(), 'Updating…');
    } finally {
      failedRead.release();
    }
    await status.getByText('Stale read').waitFor();
    assert.equal(await page.locator('.utb-inbox').getAttribute('data-inbox-count'), '—');
    assert.equal(await page.getByRole('button', { name: 'Stop agents' }).isEnabled(), true);
    fixture.setWorkboardReachable(true);
    const reconnecting = fixture.hold(url => url.pathname === '/api/om');
    try {
      await read();
      await reconnecting.requested;
      assert.equal(await status.getAttribute('aria-busy'), 'true');
      assert.equal((await status.textContent()).trim(), 'Reconnecting…');
    } finally {
      reconnecting.release();
    }
    await page.getByRole('link', { name: 'Agents · 10 working' }).waitFor();
    assert.equal(await status.getAttribute('aria-busy'), null);
  } finally {
    fixture.setWorkboardReachable(true);
    await context.close();
  }
}

async function dropFile(page, target, name) {
  const prevented = await page.locator(target).evaluate((element, filename) => {
    const dataTransfer = new DataTransfer();
    dataTransfer.items.add(new File(['drop fixture'], filename, { type: 'text/plain' }));
    const fire = type => element.dispatchEvent(new DragEvent(type, { bubbles: true, cancelable: true, dataTransfer }));
    return [fire('dragenter'), fire('dragover'), fire('drop')];
  }, name);
  assert.deepEqual(prevented, [false, false, false], target + ' handles file drops');
}

async function browserActions(browser, fixture) {
  const { context, page, diagnostics } = await open(browser, fixture, ROUTES.browser, [750, 665]);
  try {
    await context.grantPermissions(['clipboard-read', 'clipboard-write'], { origin: fixture.base });
    const url = page.url();
    const documentRoot = await page.locator('[data-page-root]').elementHandle();
    const top = page.locator('#browser-topbar');
    assert.match(await top.locator('#control-state-label').textContent(), /Agent in control ·\s+Scout/);
    assert.equal((await top.locator('.utb-status > span').textContent()).trim(), 'Desktop · connected since 15:58');
    assert.equal(await page.locator('#viewer-bar #control-state').count(), 0, 'control appears only in the top bar');
    assert.equal(await page.locator('#takeover-overlay').isHidden(), true);
    assert.equal(await page.locator('#passwords-drawer').isHidden(), true);
    await top.getByRole('button', { name: 'Take control' }).click();
    const prompt = page.getByRole('alertdialog', { name: 'Take over the browser?' });
    await prompt.waitFor();
    assert.match(await prompt.textContent(), /Scout is reading a fixture page/);
    await prompt.getByRole('button', { name: 'Cancel' }).click();
    await prompt.waitFor({ state: 'hidden' });
    assert.deepEqual(fixture.controls, [], 'cancelling the prompt sends no control action');
    await top.getByRole('button', { name: 'Stop agents' }).click();
    await top.getByRole('button', { name: 'Resume agents' }).waitFor();
    assert.equal((await top.locator('.utb-status > span').textContent()).trim(), 'Stopped');
    assert.equal(await top.locator('.utb-status .sg.g-danger').count(), 1);
    await top.getByRole('button', { name: 'Resume agents' }).click();
    await top.getByRole('button', { name: 'Take control' }).waitFor();
    assert.equal((await top.locator('.utb-status > span').textContent()).trim(), 'Desktop · connected since 15:58');
    assert.equal(await top.locator('.utb-status .live-dot').count(), 1);
    assert.deepEqual(fixture.controls, ['stop', 'resume']);
    await top.getByRole('button', { name: 'Take control' }).click();
    await prompt.waitFor();
    await page.locator('#passwords-open').click();
    const quickFill = page.getByRole('dialog', { name: 'Passwords · quick fill' });
    await quickFill.getByRole('button', { name: 'Fill github.com / j3w1 into the tab' }).waitFor();
    assert.equal(await quickFill.getByRole('button', { name: /^Fill / }).count(), 2);
    const search = quickFill.getByRole('searchbox');
    await search.click();
    await search.fill('j3w1');
    await quickFill.getByRole('button', { name: 'Fill dev.example.com / owner into the tab' }).waitFor({ state: 'hidden' });
    for (const [name, value] of [
      ['Copy the username of github.com / j3w1', 'j3w1'],
      ['Copy the Default password of github.com / j3w1', 'fixture-password'],
      [/^Copy code 482 175/, '482175'],
    ]) {
      await quickFill.getByRole('button', { name }).click();
      await page.waitForFunction(async expected => await navigator.clipboard.readText() === expected, value);
    }
    assert.equal(await prompt.isVisible(), true, 'quick fill works with the takeover prompt open');
    await page.goBack();
    await quickFill.waitFor({ state: 'hidden' });
    assert.equal(page.url(), url);
    assert.equal(await documentRoot.evaluate(node => node === document.querySelector('[data-page-root]')), true);
    await prompt.getByRole('button', { name: 'Cancel' }).click();
    await top.getByRole('button', { name: 'More', exact: true }).click();
    await top.getByRole('button', { name: 'Files' }).click();
    const drawer = page.getByRole('dialog', { name: 'Files' });
    try {
      await drawer.getByRole('table', { name: 'Downloads, newest first' }).waitFor({ timeout: 6000 });
    } catch (error) {
      const state = await page.locator('#files-drawer').evaluate(node => ({
        open: !node.hidden, height: node.getBoundingClientRect().height,
        feedback: node.querySelector('#files-root').textContent,
        tables: node.querySelectorAll('[role="table"]').length,
      }));
      throw new Error(JSON.stringify({ ...state, diagnostics: diagnostics.all() }), { cause: error });
    }
    assert.equal(await drawer.locator('.file-name').first().textContent(), SENTINEL);
    await downloadFile(page, drawer, APOSTROPHE_FILE);
    assert.deepEqual(fixture.saves, [APOSTROPHE_FILE]);
    await dropFile(page, '#files-title', 'drawer-drop.txt');
    await drawer.getByRole('link', { name: 'Download drawer-drop.txt' }).waitFor();
    assert.deepEqual(fixture.uploads, [{ name: 'drawer-drop.txt', body: 'drop fixture', csrf: 'fixture-csrf' }]);
    await page.goBack();
    await drawer.waitFor({ state: 'hidden' });
    assert.equal(page.url(), url);
    assert.equal(await documentRoot.evaluate(node => node === document.querySelector('[data-page-root]')), true);
    await page.goForward();
    await drawer.waitFor();
    await drawer.getByRole('button', { name: 'Close' }).click();
    await drawer.waitFor({ state: 'hidden' });
    await top.getByRole('button', { name: 'More', exact: true }).click();
    await top.getByRole('button', { name: 'Connection details' }).click();
    const details = page.getByRole('dialog', { name: 'Connection details' });
    await details.getByRole('button', { name: 'Copy 3', exact: true }).click();
    await page.waitForFunction(async () => await navigator.clipboard.readText() === '3');
    await details.getByRole('button', { name: 'Close' }).click();
    assert.deepEqual(diagnostics.all(), []);

    await top.getByRole('button', { name: 'Take control' }).click();
    await prompt.waitFor();
    await page.locator('#passwords-open').click();
    const vault = page.waitForResponse(response => response.url() === fixture.base + VAULT_ROUTE);
    await quickFill.getByRole('link', { name: 'All accounts' }).click();
    assert.equal((await vault).status(), 200);
    await page.waitForURL(fixture.base + VAULT_ROUTE);
    await page.locator('#accounts-section #notices').waitFor();
    assert.deepEqual(diagnostics.all(), []);
  } finally {
    await context.close();
  }
}

async function browserFreshness(browser, fixture) {
  const { context, page, diagnostics } = await open(browser, fixture, ROUTES.browser, [1440, 900], { holdRfb: true });
  const read = () => page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
  const settleRfb = detail => page.evaluate(detail => dispatchEvent(new CustomEvent('fixture-settle-rfb', { detail })), detail);
  const top = page.locator('#browser-topbar');
  const status = top.locator('.utb-status');
  try {
    // 1. Desktop connecting shows busy glyph + aria-busy="true" once controller status reveals .utb-status.
    await top.getByText(/Agent in control ·\s+Scout/).waitFor();
    assert.equal(await status.getAttribute('aria-hidden'), null);
    assert.equal(await status.getAttribute('aria-busy'), 'true');
    assert.equal(await status.locator('.sg.g-working').count(), 1);
    assert.equal((await status.locator('> span').textContent()).trim(), 'Desktop · connecting');

    // 2. Desktop unreachable shows stale glyph (g-info).
    await settleRfb('disconnect');
    await status.getByText('Desktop · not reachable').waitFor();
    assert.equal(await status.getAttribute('aria-busy'), null);
    assert.equal(await status.locator('.sg.g-info').count(), 1);

    // 3. Desktop connected shows live-dot (wait for the retry handshake before settling it).
    await page.waitForFunction(() => document.querySelector('#conn-state').textContent === 'connecting');
    await settleRfb('connect');
    await status.getByText('Desktop · connected since 15:58').waitFor();
    assert.equal(await status.getAttribute('aria-busy'), null);
    assert.equal(await status.locator('.live-dot').count(), 1);

    // 4. Shared Workboard freshness quartet on Browser: Updating -> Stale read -> Reconnecting -> live.
    fixture.setWorkboardReachable(false);
    const failedRead = fixture.hold(url => url.pathname === '/api/om');
    try {
      await read();
      await failedRead.requested;
      assert.equal(await status.getAttribute('aria-busy'), 'true');
      assert.equal(await status.locator('.sg.g-working').count(), 1);
      assert.equal((await status.locator('> span').textContent()).trim(), 'Updating…');
    } finally {
      failedRead.release();
    }
    await status.getByText('Stale read').waitFor();
    assert.equal(await status.locator('.sg.g-info').count(), 1);
    assert.equal(await top.locator('.utb-inbox').getAttribute('data-inbox-count'), '—');

    fixture.setWorkboardReachable(true);
    const reconnecting = fixture.hold(url => url.pathname === '/api/om');
    try {
      await read();
      await reconnecting.requested;
      assert.equal(await status.getAttribute('aria-busy'), 'true');
      assert.equal(await status.locator('.sg.g-working').count(), 1);
      assert.equal((await status.locator('> span').textContent()).trim(), 'Reconnecting…');
    } finally {
      reconnecting.release();
    }
    await status.getByText('Desktop · connected since 15:58').waitFor();
    assert.equal(await status.getAttribute('aria-busy'), null);
    assert.equal(await status.locator('.live-dot').count(), 1);

    // 5. Stopped state overrides .utb-status even across Workboard refresh, and Resume restores live status.
    await top.getByRole('button', { name: 'Stop agents' }).click();
    await top.getByRole('button', { name: 'Resume agents' }).waitFor();
    assert.equal((await status.locator('> span').textContent()).trim(), 'Stopped');
    assert.equal(await status.locator('.sg.g-danger').count(), 1);
    const stoppedRead = fixture.hold(url => url.pathname === '/api/om');
    try {
      await read();
      await stoppedRead.requested;
      assert.equal((await status.locator('> span').textContent()).trim(), 'Stopped');
      assert.equal(await status.locator('.sg.g-danger').count(), 1);
    } finally {
      stoppedRead.release();
    }
    await top.getByRole('button', { name: 'Resume agents' }).click();
    await top.getByRole('button', { name: 'Take control' }).waitFor();
    await status.getByText('Desktop · connected since 15:58').waitFor();
    assert.equal(await status.locator('.live-dot').count(), 1);
    const unexpected = diagnostics.all().filter(entry =>
      entry !== 'console.error: Failed when connecting: Connection closed (code: 1006)'
      && entry !== 'console.error: Failed to load resource: the server responded with a status of 503 (Service Unavailable)'
      && !entry.endsWith('/api/om?view=now'));
    assert.deepEqual(unexpected, []);
  } finally {
    fixture.setWorkboardReachable(true);
    await context.unrouteAll({ behavior: 'wait' });
    await context.close();
  }
}

async function browserConnecting(browser, fixture, rfbFirst = null, replacement = null) {
  const controller = fixture.hold(url => url.pathname === '/api/status', { all: true });
  const { context, page, diagnostics, status } = await open(browser, fixture, ROUTES.browser, [1440, 900], { holdRfb: true });
  try {
    await controller.requested;
    assert.equal(status, 200);
    const bar = page.locator('#browser-topbar');
    const controllerReplies = [];
    page.on('response', response => {
      if (new URL(response.url()).pathname === '/api/status') controllerReplies.push(response.status());
    });
    const settleRfb = detail => page.evaluate(detail => dispatchEvent(new CustomEvent('fixture-settle-rfb', { detail })), detail);
    const startup = async message => {
      assert.deepEqual(controllerReplies, [], 'all controller status replies are still held');
      const state = bar.getByRole('status');
      assert.deepEqual(await state.allTextContents(), [message], 'one accessible startup status');
      assert.equal(await state.isVisible(), true);
      const visibleStates = page.getByText(/connecting|desktop connected|desktop not reachable/i).and(page.locator(':visible'));
      assert.deepEqual(await visibleStates.allTextContents(), [message], 'one visible startup status');
      assert.equal(await bar.getByRole('button', { name: 'Take control' }).count(), 0);
    };
    const settleStartup = async outcome => {
      await settleRfb(outcome);
      await page.waitForFunction(expected => document.querySelector('#conn-state').textContent === expected,
        outcome === 'connect' ? 'connected' : 'disconnected');
      await startup(outcome === 'connect' ? 'Desktop connected' : 'Desktop not reachable');
      assert.equal(await page.locator('#screen-msg').isVisible(), outcome === 'disconnect');
    };
    assert.equal(await bar.getByText(/connecting/i).and(page.locator(':visible')).count(), 1);
    assert.equal(await page.getByText('The desktop appears here').isVisible(), true);
    if (rfbFirst) {
      await settleStartup(rfbFirst);
    } else await startup('Connecting…');
    if (replacement) {
      await bar.getByRole('button', { name: 'More', exact: true }).click();
      await bar.getByRole('button', { name: 'Reconnect', exact: true }).click();
      assert.equal(await page.locator('#conn-state').textContent(), 'connecting');
      await startup('Connecting…');
      await settleStartup(replacement);
    }
    const outcome = replacement ?? rfbFirst;
    if (outcome === 'disconnect') {
      // Leave the next handshake paused too. The failed attempt's reason stays visible during the retry.
      await page.waitForFunction(() => document.querySelector('#conn-state').textContent === 'connecting');
      await startup('Desktop not reachable');
    }
    controller.release();
    await bar.getByText(/Agent in control ·\s+Scout/).waitFor();
    assert.ok(controllerReplies.includes(200));
    assert.equal(await bar.locator('#desktop-startup-status').isHidden(), true);
    if (outcome !== 'connect') await settleRfb('connect');
    await bar.getByText('Desktop · connected since 15:58').waitFor();
    assert.equal(await bar.getByRole('button', { name: 'Take control' }).isEnabled(), true);
    assert.deepEqual(diagnostics.all(), outcome === 'disconnect'
      ? ['console.error: Failed when connecting: Connection closed (code: 1006)'] : []);
  } finally {
    controller.release();
    await context.unrouteAll({ behavior: 'wait' });
    await context.close();
  }
}

async function mobileNavigation(browser, fixture) {
  const { context, page, diagnostics } = await open(browser, fixture, ROUTES.browser, [411, 793]);
  try {
    const picker = page.getByRole('button', { name: 'Page: Browser. Switch page' });
    const nav = page.getByRole('navigation', { name: 'Primary pages' });
    assert.equal(await nav.isVisible(), false);
    await picker.click();
    assert.deepEqual(await nav.getByRole('link').allTextContents(), ['Work', 'Browser', 'Phone']);
    assert.equal(await nav.getByRole('link', { name: 'Browser' }).getAttribute('aria-current'), 'page');
    await page.keyboard.press('Escape');
    assert.equal(await nav.isVisible(), false);
    assert.equal(await picker.evaluate(node => node === document.activeElement), true);
    await page.getByRole('button', { name: 'More control actions' }).click();
    assert.equal(await page.getByRole('group', { name: 'Control actions' })
      .getByText('Agents · 10 working', { exact: true }).isVisible(), true);
    await page.keyboard.press('Escape');
    const inbox = page.getByRole('button', { name: /^Needs you:/ });
    await inbox.click();
    const dialog = page.getByRole('dialog', { name: 'Needs you' });
    await dialog.waitFor();
    const targets = await dialog.getByRole('link').evaluateAll(links => links.map(link => link.getAttribute('href')));
    assert.ok(targets.length > 0 && targets.every(href => href.startsWith('/')));
    await page.keyboard.press('Escape');
    assert.equal(await page.getByRole('dialog', { name: 'Needs you' }).count(), 0);
    assert.equal(await inbox.evaluate(node => node === document.activeElement), true);
    assert.deepEqual(diagnostics.all(), []);
  } finally {
    await context.close();
  }
}

async function passwordActions(browser, fixture) {
  const { context, page, diagnostics } = await open(browser, fixture, ROUTES.passwords, [411, 793]);
  try {
    const card = page.locator('.wait-card');
    assert.equal(await card.locator('.wait-card-title').textContent(), 'GitHub · ' + SENTINEL);
    const code = card.getByRole('textbox', { name: 'Code' });
    await code.fill('482175');
    const exchange = fixture.hold(url => url.pathname === '/api/auth/submit');
    try {
      await card.getByRole('button', { name: 'Submit to GitHub' }).click();
      await exchange.requested;
      assert.equal(await code.inputValue(), '', 'the typed code is cleared while submit is pending');
    } finally {
      exchange.release();
    }
    await card.getByText('Sent: accepted').waitFor();
    assert.deepEqual(fixture.signIns, [{ request_id: 'fixture-wait', value: '482175', csrf: 'fixture-csrf' }]);
    const root = await page.locator('[data-page-root]').elementHandle();
    await page.getByRole('tab', { name: /^Vault,/ }).click();
    assert.equal(new URL(page.url()).pathname, '/passwords/vault');
    assert.equal(await page.getByRole('tabpanel', { name: 'Accounts' }).isVisible(), true);
    await page.goBack();
    assert.equal(new URL(page.url()).pathname, ROUTES.passwords);
    assert.equal(await card.isVisible(), true);
    assert.equal(await root.evaluate(node => node.isConnected), true, 'the section switch kept the current page');
    assert.deepEqual(diagnostics.all(), []);
  } finally {
    await context.close();
  }
}

async function passwordTables(browser, fixture) {
  const { context, page, diagnostics } = await open(browser, fixture, ROUTES.passwords, [411, 793]);
  try {
    const assertReachable = async button => {
      await button.scrollIntoViewIfNeeded();
      const bounds = await button.evaluate(node => {
        const box = node.getBoundingClientRect();
        const scroller = node.closest('.t-scroll').getBoundingClientRect();
        return { left: box.left, right: box.right, min: Math.max(0, scroller.left), max: Math.min(innerWidth, scroller.right),
          documentWidth: document.documentElement.scrollWidth, viewportWidth: innerWidth };
      });
      assert.ok(bounds.left >= bounds.min - 0.5 && bounds.right <= bounds.max + 0.5, JSON.stringify(bounds));
      assert.equal(bounds.documentWidth, bounds.viewportWidth);
    };
    await page.getByRole('tab', { name: /^Vault,/ }).click();
    await assertReachable(page.getByRole('button', { name: 'Copy the Default password of github.com / j3w1' }));
    await Promise.all([
      page.waitForResponse(response => new URL(response.url()).pathname === '/api/pm/tree' && response.ok()),
      page.getByRole('toolbar', { name: 'Accounts' }).getByRole('button', { name: 'Refresh', exact: true }).click(),
    ]);
    await page.getByRole('tab', { name: /^To save,/ }).click();
    await assertReachable(page.getByRole('button', { name: 'Dismiss', exact: true }));

    await page.setViewportSize({ width: 1440, height: 900 });
    await page.getByRole('tab', { name: /^Vault,/ }).click();
    const detail = page.locator('#detail-title');
    assert.match(await detail.textContent(), /github\.com \/ j3w1/);
    await page.locator('#accounts').getByRole('link', { name: 'dev.example.com / owner', exact: true }).click();
    const accountPath = new URL(page.url()).pathname;
    assert.match(accountPath, /^\/passwords\/accounts\//);
    assert.match(await detail.textContent(), /dev\.example\.com \/ owner/);
    await page.goBack();
    assert.equal(new URL(page.url()).pathname, VAULT_ROUTE);
    assert.match(await detail.textContent(), /github\.com \/ j3w1/);
    await page.goForward();
    assert.equal(new URL(page.url()).pathname, accountPath);
    assert.match(await detail.textContent(), /dev\.example\.com \/ owner/);
    assert.deepEqual(diagnostics.all(), []);
  } finally {
    await context.close();
  }
}

async function passwordFidelity(browser, fixture) {
  const { context, page, diagnostics } = await open(browser, fixture, ROUTES.passwords, [411, 793]);
  try {
    await page.locator('[data-topbar]').getByText('3 sign-ins', { exact: true }).waitFor({ state: 'attached' });
    const form = page.getByRole('article', { name: /^Code wait: Build service/ }).locator('form');
    await form.getByRole('textbox', { name: 'Code' }).focus();
    await page.evaluate(() => {
      // Simulate a keyboard that leaves the layout viewport unchanged.
      Object.defineProperty(visualViewport, 'height', { configurable: true, value: 486 });
      visualViewport.dispatchEvent(new Event('resize'));
    });
    await page.waitForFunction(() => {
      const form = document.activeElement?.form;
      if (!form) return false;
      const bounds = form.getBoundingClientRect();
      return bounds.top >= visualViewport.offsetTop
        && bounds.bottom <= visualViewport.offsetTop + visualViewport.height;
    });
    assert.deepEqual(diagnostics.all(), []);
  } finally {
    await context.close();
  }
}

async function passwordPoll(browser, fixture) {
  const { context, page, diagnostics } = await open(browser, fixture, ROUTES.passwords, [411, 793], { clock: true });
  try {
    const code = page.getByRole('textbox', { name: 'Code' });
    const signIns = page.getByRole('tab', { name: /^Sign-ins,/ });
    const vault = page.getByRole('tab', { name: /^Vault,/ });
    await code.fill('482');
    const original = await code.elementHandle();
    fixture.showAccounts(true);
    await page.clock.fastForward(30_000);
    await vault.getByText('2', { exact: true }).waitFor();
    assert.equal(await original.evaluate(node => node.isConnected && node === document.activeElement), true);
    assert.equal(await code.inputValue(), '482');

    await signIns.focus();
    const tab = await signIns.elementHandle();
    fixture.showAccounts(false);
    await page.clock.fastForward(30_000);
    await vault.getByText('0', { exact: true }).waitFor();
    assert.equal(await tab.evaluate(node => node.isConnected && node === document.activeElement), true);
    assert.equal(await code.inputValue(), '482');
    assert.deepEqual(diagnostics.all(), []);
  } finally {
    await context.close();
  }
}

// An in-memory RFB handshake for the served viewer. No request reaches a WebSocket transport.
function offlineSockets({ holdRfb, phone = false, phoneSize = [57, 110] }) {
  const [phoneWidth, phoneHeight] = phoneSize;
  class FixtureSocket extends EventTarget {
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
    phase = 0;
    painted = false;

    constructor(url) {
      super();
      const parsed = new URL(url);
      const paths = phone ? ['/ws/phone', '/ws/presence'] : ['/ws/vnc', '/ws/events', '/ws/presence'];
      if (parsed.host !== location.host ||
          !paths.includes(parsed.pathname)) {
        throw new Error('unexpected socket in the viewer fixture');
      }
      this.path = parsed.pathname;
      this.isPicture = this.path !== '/ws/presence' && this.path !== '/ws/events';
      const open = () => {
        if (this.readyState !== FixtureSocket.CONNECTING) return;
        this.readyState = FixtureSocket.OPEN;
        this.emit('open', new Event('open'));
        if (this.isPicture) this.reply(new TextEncoder().encode('RFB 003.008\n'));
      };
      if (holdRfb && this.path === '/ws/vnc') {
        addEventListener('fixture-settle-rfb', event => {
          if (event.detail === 'connect') open();
          else {
            this.readyState = FixtureSocket.CLOSED;
            this.emit('close', new CloseEvent('close', { code: 1006, wasClean: false }));
          }
        }, { once: true });
      } else setTimeout(open, 0);
    }

    emit(type, event) {
      this['on' + type]?.(event);
      this.dispatchEvent(event);
    }

    reply(data) {
      setTimeout(() => this.emit('message', new MessageEvent('message', { data: data.buffer })), 0);
    }

    send(data) {
      if (!this.isPicture) return;
      if (this.phase === 0) this.reply(new Uint8Array([1, 1]));
      else if (this.phase === 1) this.reply(new Uint8Array(4));
      else if (this.phase === 2) {
        const label = new TextEncoder().encode(phone ? 'Phone' : 'Fixture desktop');
        const init = new Uint8Array(24 + label.length);
        const view = new DataView(init.buffer);
        view.setUint16(0, phone ? phoneWidth : 1920);
        view.setUint16(2, phone ? phoneHeight : 1080);
        init.set([32, 24, 0, 1, 0, 255, 0, 255, 0, 255, 16, 8], 4);
        view.setUint32(20, label.length);
        init.set(label, 24);
        this.reply(init);
      } else if (phone && !this.painted && new Uint8Array(data)[0] === 3) {
        this.painted = true;
        const label = new TextEncoder().encode('phone:' + 'a'.repeat(16) + ':1');
        const marker = 16 + phoneWidth * phoneHeight * 4;
        const picture = new Uint8Array(marker + 16 + label.length);
        const view = new DataView(picture.buffer);
        view.setUint16(2, 2);
        view.setUint16(8, phoneWidth);
        view.setUint16(10, phoneHeight);
        picture.fill(16, 16, marker);
        view.setInt32(marker + 8, -307);
        view.setUint32(marker + 12, label.length);
        picture.set(label, marker + 16);
        this.reply(picture);
      }
      this.phase++;
    }

    close() {
      this.readyState = FixtureSocket.CLOSED;
      this.emit('close', new CloseEvent('close', { wasClean: true }));
    }
  }

  window.WebSocket = FixtureSocket;
}

async function open(browser, fixture, route, [width, height], { clock = false, touchOverride = null, holdRfb = false } = {}) {
  const touch = touchOverride === null ? TOUCH_WIDTHS.has(width) : touchOverride;
  const phone = route === ROUTES.phone;
  const shape = width >= 600 && width < 900 ? 'inner' : 'cover';
  const originViolations = [];
  const context = await createGuardedContext(browser, fixture.base, {
    viewport: { width, height }, colorScheme: 'dark', hasTouch: touch, isMobile: touch, reducedMotion: 'reduce',
    ...(phone ? { extraHTTPHeaders: { 'X-Fixture-Phone-Shape': shape } } : {}),
  }, { onViolation: message => originViolations.push(message) });
  if (!clock && ![ROUTES.browser, ROUTES.phone].includes(route)) await context.addInitScript(frozenClockScript(FIXTURE_CLOCK));
  // Route and markup checks exercise the real UI with its HTTP event snapshots. L3 prohibits any socket transport here.
  await context.addInitScript(offlineSockets, { holdRfb, phone, phoneSize: PHONE_RFB[shape] });
  const page = await context.newPage();
  if (clock) await page.clock.install({ time: FIXTURE_CLOCK.epochMs });
  else if (route === ROUTES.browser) await page.clock.setFixedTime(CONNECTED_AT);
  else if (route === ROUTES.phone) await page.clock.setFixedTime(PHONE_CONNECTED_AT);
  const diagnostics = attachPageDiagnostics(page, { originViolations });
  const response = await page.goto(fixture.base + route + FIXTURE);
  await waitForPageReady(page);
  if (route === ROUTES.browser && !holdRfb) {
    await page.waitForFunction(() => document.querySelector('#conn-state')?.textContent === 'connected');
    await page.waitForFunction(() => document.querySelector('#control-state-label')?.textContent.includes('Scout'));
    await page.clock.setFixedTime(FIXTURE_CLOCK.epochMs);
    await assertInformativeTooltips(page);
  }
  if (route === ROUTES.phone) {
    await page.locator('#phone-view[data-phone-status="ready"] .phone-stage[data-stream="live"]').waitFor();
    await page.locator('[data-link-panel="live"]').first().waitFor({ state: 'attached' });
  }
  return { context, page, diagnostics, status: response.status() };
}

async function layout(browser, fixture, route, mode) {
  for (const screen of SCREENS) {
    const { context, page, diagnostics, status } = await open(browser, fixture, route, screen);
    const at = route + ' ' + screen.join('×');
    try {
      const seen = await page.evaluate(() => {
        const comparePointer = (nodes, root) => {
          const touch = root.getAttribute('data-touch');
          const measure = node => {
            const { x, y, width, height } = node.getBoundingClientRect();
            return { x, y, width, height };
          };
          const touchBoxes = nodes.map(measure);
          root.removeAttribute('data-touch');
          const mouseBoxes = nodes.map(measure);
          root.setAttribute('data-touch', touch);
          return { count: nodes.length, stable: touchBoxes.every((box, i) => (
            Object.keys(box).every(key => Math.abs(box[key] - mouseBoxes[i][key]) <= 0.5)
          )) };
        };
        const root = document.querySelector('[data-page-root]');
        const touch = root.hasAttribute('data-touch');
        return {
          roots: document.querySelectorAll('[data-page-root]').length,
          bars: document.querySelectorAll('[data-page-root] [data-topbar]').length,
          inlineStyle: document.querySelectorAll('style').length,
          scroll: document.documentElement.scrollWidth,
          width: innerWidth,
          face: getComputedStyle(document.body).fontFamily,
          fileTargets: touch && comparePointer([...root.querySelectorAll('.files-view .data-row :is(button, a)')], root),
          browserTargets: touch && comparePointer([...root.querySelectorAll('#browser-topbar :is(#takeover, #control-more, #stop, #more-toggle)')]
            .filter(node => node.getBoundingClientRect().height > 0), root),
          touch,
          wrapsBadge: [...document.querySelectorAll('.utb-status .sg, .sub-tab .cnt')].some(
            part => part.closest('p, code, em, strong'),
          ),
        };
      });
      assert.equal(status, route === ROUTES.missing ? 404 : 200, at);
      assert.deepEqual([seen.roots, seen.bars, seen.inlineStyle], [1, 1, 0], at);
      assert.ok(seen.scroll <= seen.width, at + ' page overflows horizontally');
      assert.match(seen.face, /CE Source Code Pro/, at);
      assert.equal(seen.wrapsBadge, false, at + ' a status part sits inside a text run');
      if (seen.touch && route === ROUTES.files) {
        assert.ok(seen.fileTargets.count > 0 && seen.fileTargets.stable, at + ' file actions grow or move on touch');
      }
      if (seen.touch && route === ROUTES.browser) {
        assert.ok(seen.browserTargets.count === 4 && seen.browserTargets.stable, at + ' Browser bar actions grow or move on touch');
      }
      await guardedLayout(context, page, screen, mode);
      if (route === ROUTES.phone) await phoneLayout(page, screen[0], seen.touch, at);
      assert.equal(await measurePlatformFont(context, page), INDEX.font.used, at + ' rendered with wrong served font');
      const faults = diagnostics.all().filter(fault =>
        route !== ROUTES.missing || !fault.endsWith('/missing' + FIXTURE) && !fault.includes('status of 404 (Not Found)'),
      );
      assert.deepEqual(faults, [], at);
    } finally {
      await context.close();
    }
  }
}

async function phoneLayout(page, width, touch, at) {
  assert.equal(await page.locator('.phone-pick .phone-reconnect').count(), 0, at + ' no extra Reconnect button in subbar');
  const menuReconnect = await page.evaluate(() => {
    const button = document.querySelector('#phone-control-menu .phone-reconnect');
    return Boolean(button && !button.hidden && !button.disabled);
  });
  assert.ok(menuReconnect, at + ' Reconnect screen stays available in Phone control menu');
  const dock = page.locator('.ph-dock');
  const keySizes = await dock.locator('button').evaluateAll(buttons => buttons.map(button => {
    const box = button.getBoundingClientRect();
    const hit = getComputedStyle(button, '::after');
    return { height: box.height, hitHeight: Math.max(box.height, parseFloat(hit.height) || 0) };
  }));
  assert.deepEqual(keySizes.map(k => k.height), Array(5).fill(36), at + ' key drawn heights');
  if (touch) assert.ok(keySizes.every(k => k.hitHeight >= 44), at + ' key touch hit targets');
  const narrow = width < 600;
  if (narrow) {
    const strip = page.locator('.lat-strip');
    const box = await strip.boundingBox();
    const keys = await dock.boundingBox();
    assert.equal(box.height, 44, at + ' cover Link row');
    assert.ok(keys.y + keys.height <= box.y, at + ' Link row under the keys');
    assert.equal(await strip.getAttribute('aria-controls'), 'phone-link-sheet', at);
    await strip.click();
    await page.locator('#phone-link-sheet[open]').waitFor();
  }
  const meter = page.locator(narrow ? '#phone-link-sheet .lat' : '.ph-side .lat');
  assert.equal(await meter.getAttribute('data-state'), 'live', at);
  assert.equal(await meter.locator('[data-lat-now] .sg[class*="g-"]').count(), 1, at);
  assert.match(await meter.locator('[data-lat-now] b').textContent(), /\d/, at);
  assert.match(await meter.getByRole('img').getAttribute('aria-label'), /Last 5 minutes/, at);
  assert.match(await meter.locator('.lat-warn').textContent(), /150 ms/, at);
  assert.deepEqual(await meter.locator('.lat-stats dt').allTextContents(), ['median', 'p95', 'worst', 'lost'], at);
  assert.equal(await meter.locator('svg path.lat-line').count(), 1, at);
  assert.equal(await meter.locator('.lat-line').evaluate(line => getComputedStyle(line).stroke), 'rgb(247, 63, 53)', at);
  assert.ok(await meter.evaluate(node => node.scrollWidth <= node.clientWidth + 1), at + ' meter fits the panel');
  assert.equal(await meter.locator('[data-screen-delay]').count(), 1, at + ' second Link value');
  if (narrow) {
    const close = page.getByRole('button', { name: 'Close the latency meter' });
    const target = await close.evaluate(node => {
      const box = node.getBoundingClientRect();
      const hit = getComputedStyle(node, '::after');
      return Math.min(Math.max(box.width, parseFloat(hit.width) || 0), Math.max(box.height, parseFloat(hit.height) || 0));
    });
    assert.ok(target >= 44, at + ' sheet close target');
    await page.keyboard.press('Escape');
    assert.equal(await page.locator('#phone-link-sheet[open]').count(), 0, at + ' Escape closes the sheet');
    return;
  }
  const compactControls = await page.locator('.ph-side :is(.phone-takeover, .phone-watch, .phone-devices button, .code-row button)')
    .evaluateAll(controls => controls.filter(node => node.checkVisibility()).map(node => ({
      actual: node.getBoundingClientRect().height, seg: Boolean(node.closest('.seg')), field: Boolean(node.closest('.code-row')),
    })));
  assert.ok(compactControls.length > 0, at + ' side controls');
  for (const { actual } of compactControls) {
    const expected = 24;
    assert.ok(Math.abs(actual - expected) <= 0.5, at + ' I11 control height ' + actual + ', expected ' + expected);
  }
}

async function fileActions(browser, fixture) {
  const { context, page, diagnostics } = await open(browser, fixture, ROUTES.files, [1440, 900]);
  try {
    await context.grantPermissions(['clipboard-read', 'clipboard-write'], { origin: fixture.base });
    assert.equal(await page.getByRole('button', { name: 'Stop agents' }).count(), 1);
    assert.equal(await page.getByRole('button', { name: 'Control menu' }).count(), 1);
    const rows = page.getByRole('table', { name: 'Downloads, newest first' }).getByRole('row');
    assert.equal(await rows.count(), 4);
    assert.equal(await rows.first().locator('.file-name').textContent(), SENTINEL);
    const pending = fixture.hold(url => url.pathname === '/api/files');
    try {
      await page.getByRole('button', { name: 'More', exact: true }).click();
      await page.getByRole('button', { name: 'Refresh' }).click();
      await pending.requested;
      assert.equal(await rows.count(), 4, 'the displayed rows stay during refresh');
    } finally {
      pending.release();
    }
    await page.getByRole('button', { name: 'Show all 5' }).click();
    assert.equal(await rows.count(), 5);
    await page.getByRole('button', { name: 'Copy the path of ' + APOSTROPHE_FILE }).click();
    await page.waitForFunction(async name => await navigator.clipboard.readText() === '/fixture/downloads/' + name, APOSTROPHE_FILE);
    await downloadFile(page, rows.first(), SENTINEL);
    await downloadFile(page, page, APOSTROPHE_FILE);
    assert.deepEqual(fixture.saves, [SENTINEL, APOSTROPHE_FILE]);
    await page.locator('#pick').setInputFiles({ name: 'upload.txt', mimeType: 'text/plain', buffer: Buffer.from('upload fixture') });
    await page.getByRole('link', { name: 'Download upload.txt' }).waitFor();
    await dropFile(page, 'body', 'body-drop.txt');
    await page.getByRole('link', { name: 'Download body-drop.txt' }).waitFor();
    assert.deepEqual(fixture.uploads, [
      { name: 'upload.txt', body: 'upload fixture', csrf: 'fixture-csrf' },
      { name: 'body-drop.txt', body: 'drop fixture', csrf: 'fixture-csrf' },
    ]);
    assert.deepEqual(diagnostics.all(), []);
  } finally {
    await context.close();
  }
}

async function downloadFile(page, scope, name) {
  const saved = page.waitForEvent('download');
  await scope.getByRole('link', { name: 'Download ' + name }).click();
  const download = await saved;
  assert.equal(await download.failure(), null);
  assert.equal(readFileSync(await download.path(), 'utf8'), 'fixture file');
}

async function filesEvidence(browser, fixture) {
  // The indexed file-arrived states depict a separate deep link. The approved
  // /files PNGs show Downloads, so Evidence gets a served layout/interaction proof.
  for (const screen of ASSERTED) {
    const { context, page, diagnostics } = await open(browser, fixture, ROUTES.files, screen);
    const pending = fixture.hold(url => url.pathname === '/api/evidence');
    try {
      const downloads = page.getByRole('tab', { name: /^Downloads,/ });
      const evidence = page.getByRole('tab', { name: /^Evidence,/ });
      const [downloadsNode, evidenceNode] = await Promise.all([downloads.elementHandle(), evidence.elementHandle()]);
      const focused = () => evidenceNode.evaluate(node => node.isConnected && node === document.activeElement);
      await downloads.press('ArrowRight');
      await pending.requested;
      assert.equal(await focused(), true, 'the original Evidence tab receives keyboard focus');
      pending.release();
      await page.getByRole('tab', { name: 'Evidence, read-only' }).waitFor();
      assert.equal(await focused(), true, 'the Evidence reply keeps the original focused tab');
      assert.equal(await downloadsNode.evaluate(node => node.isConnected && node.tabIndex === -1), true);
      assert.equal(await evidence.getAttribute('aria-selected'), 'true');
      const leaf = page.getByRole('button', { name: /Findings <review>\.md/ });
      await leaf.waitFor();
      assert.equal(await leaf.getAttribute('aria-pressed'), 'true', 'the newest evidence is preselected');
      await leaf.click();
      const preview = page.locator('#evidence-preview-body');
      await page.waitForFunction(text => document.querySelector('#evidence-preview-body').textContent === text, EVIDENCE_TEXT);
      assert.equal(await leaf.getAttribute('aria-pressed'), 'true');
      assert.equal(await preview.locator('img').count(), 0, 'redacted preview remains literal text');
      const lines = await preview.locator('span.l').evaluateAll(nodes => nodes.map(node => ({
        top: node.getBoundingClientRect().top,
        height: node.getBoundingClientRect().height,
        lineHeight: parseFloat(getComputedStyle(node).lineHeight),
      })));
      assert.equal(lines.length, 4);
      for (const i of [1, 2]) {
        assert.equal(lines[i].height, lines[i].lineHeight, `${screen}: blank line ${i + 1} has one line of height`);
        assert.equal(lines[i + 1].top - lines[i].top, lines[i].lineHeight, `${screen}: line numbers have distinct rows`);
      }
      assert.equal(await page.locator('#evidence-preview-title').textContent(), EVIDENCE_PARTS.at(-1));
      assert.equal(await page.locator('#evidence-preview-title').getAttribute('data-tip'), EVIDENCE_PARTS.join('/'));
      assert.equal(await page.locator('#evidence-preview-title').getAttribute('title'), null);
      assert.equal(await preview.locator('.l.h .redact').textContent(), '[REDACTED]');
      assert.match(await leaf.textContent(), /15:58/);
      assert.equal(new URL(page.url()).pathname, EVIDENCE_PATH);
      assert.equal(await page.locator('.panel-ev-folder-head .repo').textContent(), 'fixture-project');
      const taskRow = await page.locator('#evidence-tree').evaluate(root => {
        const sub = root.querySelector('.panel-ev-sub');
        const btn = sub?.querySelector(':scope > button.ft-row.l1.panel-ev-task');
        return {
          nestedDetails: root.querySelectorAll('details details').length,
          hasSub: Boolean(sub && btn),
          name: btn?.querySelector('.panel-ev-folder-name')?.textContent || '',
          meta: btn?.querySelector('.ft-m')?.textContent || '',
          chevrons: btn ? btn.querySelectorAll('svg').length : -1,
          counts: btn ? btn.querySelectorAll('.panel-ev-count').length : -1,
          expanded: btn?.getAttribute('aria-expanded') || '',
        };
      });
      assert.deepEqual(taskRow, {
        nestedDetails: 0, hasSub: true, name: 'fixture-task', meta: '15:58',
        chevrons: 0, counts: 0, expanded: 'true',
      });
      await page.locator('.panel-ev-task', { hasText: 'fixture-task' }).click();
      assert.equal(await leaf.isVisible(), false, 'clicking a flat task sub-row collapses its files');
      await page.locator('.panel-ev-task', { hasText: 'fixture-task' }).click();
      assert.equal(await leaf.isVisible(), true, 'clicking a flat task sub-row re-expands its files');
      assert.equal(await page.locator('#panel-downloads').isHidden(), true);
      await guardedLayout(context, page, screen, 'files-evidence');
      await page.goto(fixture.base + EVIDENCE_PATH + FIXTURE);
      await page.locator('.panel-ev-file[data-arrived]').waitFor();
      assert.equal(await leaf.getAttribute('aria-pressed'), 'true');
      assert.deepEqual(diagnostics.all(), []);
    } finally {
      pending.release();
      await context.close();
    }
  }
}

async function firstPaint(browser, fixture, route, mark) {
  const sheet = route === ROUTES.phone ? 'om-phone.css' : 'om-ui.css';
  const pending = fixture.hold(url => url.pathname.endsWith('/app/' + sheet));
  const context = await createGuardedContext(browser, fixture.base, { colorScheme: 'dark', reducedMotion: 'reduce' });
  try {
    await context.addInitScript(frozenClockScript(FIXTURE_CLOCK));
    await context.addInitScript(offlineSockets, { holdRfb: false, phone: route === ROUTES.phone });
    const page = await context.newPage();
    mark('setup');
    await page.goto(fixture.base + route + FIXTURE, { waitUntil: 'commit' });
    await pending.requested;
    mark('request');
    await page.locator('[data-page-root]').waitFor({ state: 'attached' });
    // A timer, not animation frames: Chromium runs none for 30 s while a stylesheet blocks the page (#1340).
    const before = await page.evaluate(async () => {
      await new Promise(done => setTimeout(done, 500));
      return performance.getEntriesByName('first-contentful-paint').length;
    });
    mark('blockedFrames');
    assert.equal(before, 0, 'the first contentful paint waits for the carried stylesheet');
    pending.release();
    mark('release');
    await waitForPageReady(page);
    mark('readiness');
    await page.waitForFunction(() => performance.getEntriesByName('first-contentful-paint').length === 1);
    mark('paint');
    // No timing: Chromium itself says that this sheet held the paint back.
    assert.equal(await page.evaluate(name => performance.getEntriesByType('resource')
      .find(entry => new URL(entry.name).pathname.endsWith('/app/' + name))?.renderBlockingStatus, sheet), 'blocking');
    assert.equal(await page.locator('head link[rel="stylesheet"]').count(), [ROUTES.browser, ROUTES.phone].includes(route) ? 4 : 3);
    assert.equal(await page.locator('style').count(), 0);
    assert.equal(await page.locator('[data-page-root] [data-topbar]').isVisible(), true);
    if (route === ROUTES.phone) {
      await page.locator('#phone-view[data-phone-empty="true"]').waitFor();
      await page.waitForLoadState('networkidle');
    }
  } finally {
    mark('remainingAssertions');
    pending.release();
    await context.close();
  }
}

const LAUNCH_ARGS = ['--disable-partial-raster'];

function launchBrowser(chromium) {
  // Partial tile rasterization clips incremental repaints to dirty sub-rects,
  // which can drift SVG path anti-aliasing under load (#864).
  return chromium.launch({ executablePath: chromiumExecutable(), args: LAUNCH_ARGS });
}

async function main(mode) {
  const slow = mode.endsWith('-first-paint');
  const route = ROUTES[slow ? mode.slice(0, -'-first-paint'.length) : mode]
    ?? { 'browser-actions': ROUTES.browser, 'browser-connecting': ROUTES.browser, 'browser-rfb-first': ROUTES.browser,
      'browser-rfb-fails-first': ROUTES.browser, 'browser-reconnect-succeeds': ROUTES.browser,
      'browser-reconnect-fails': ROUTES.browser, 'browser-states': ROUTES.browser, 'mobile-navigation': ROUTES.browser,
      'file-actions': ROUTES.files, 'files-evidence': ROUTES.files, 'file-arrived': ROUTES.files,
      'vault-state': ROUTES.passwords, 'phone-surface': ROUTES.phone, 'password-actions': ROUTES.passwords, 'password-tables': ROUTES.passwords,
      'password-poll': ROUTES.passwords, 'passwords-states': ROUTES.passwords, 'password-fidelity': ROUTES.passwords }[mode];
  if (!route) throw new Error('unknown slice S proof');
  const timingFile = mode === 'files-first-paint' && process.env.OM_TEST_FILES_FIRST_PAINT_TIMINGS;
  const milliseconds = {};
  let last = performance.now();
  const mark = phase => {
    if (!timingFile) return;
    const now = performance.now();
    milliseconds[phase] = now - last;
    last = now;
  };
  const fixture = await startServer(route, mode);
  try {
    const { chromium } = loadPlaywright();
    const browser = await launchBrowser(chromium);
    try {
      if (slow) await firstPaint(browser, fixture, route, mark);
      else if (mode === 'files-evidence') await filesEvidence(browser, fixture);
      else if (mode === 'file-arrived') await checkSurfaceStates(browser, fixture, FILE_ARRIVED_ROUTE, 'state-file-arrived', FILE_ARRIVED_SCREENS);
      else if (mode === 'vault-state') await checkSurfaceStates(browser, fixture, ROUTES.passwords, 'state-vault', VAULT_STATE_SCREENS);
      else if (mode === 'phone-surface') await checkSurfaceStates(browser, fixture, ROUTES.phone, 'phone', ASSERTED);
      else if (mode === 'browser-actions') {
        await browserActions(browser, fixture);
        await browserFreshness(browser, fixture);
      }
      else if (mode === 'browser-connecting') await browserConnecting(browser, fixture);
      else if (mode === 'browser-rfb-first') await browserConnecting(browser, fixture, 'connect');
      else if (mode === 'browser-rfb-fails-first') await browserConnecting(browser, fixture, 'disconnect');
      else if (mode === 'browser-reconnect-succeeds') await browserConnecting(browser, fixture, 'connect', 'connect');
      else if (mode === 'browser-reconnect-fails') await browserConnecting(browser, fixture, 'connect', 'disconnect');
      else if (mode === 'browser-states') await browserStates(browser, fixture);
      else if (mode === 'mobile-navigation') await mobileNavigation(browser, fixture);
      else if (mode === 'file-actions') {
        await fileActions(browser, fixture);
        await unavailableStop(browser, fixture, ROUTES.files);
        await sharedFreshness(browser, fixture);
      }
      else if (mode === 'password-actions') await passwordActions(browser, fixture);
      else if (mode === 'password-tables') await passwordTables(browser, fixture);
      else if (mode === 'password-fidelity') await passwordFidelity(browser, fixture);
      else if (mode === 'password-poll') await passwordPoll(browser, fixture);
      else if (mode === 'passwords-states') await passwordsStates(browser, fixture);
      else await layout(browser, fixture, route, mode);
    } finally {
      await browser.close();
    }
  } finally {
    await fixture.close();
  }
  if (timingFile) {
    mark('cleanup');
    // Optional evidence for a focused run. Failure to save it cannot change the test verdict.
    try {
      writeFileSync(timingFile, JSON.stringify({ mode, milliseconds }) + '\n', { flag: 'wx', mode: 0o600 });
    } catch {
      // A missing report is visible to the caller requesting the measurement.
    }
  }
}

await main(process.argv[2]);
