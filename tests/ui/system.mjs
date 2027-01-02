// Guarded Chromium proof for System and Machine pages (renovation slice Y, v3.2.4, #791).
//
//   node tests/ui/system.mjs layout-system / layout-machine  V1-V4, I8/I11, S1-S3/M1 at all 9 sizes
//   node tests/ui/system.mjs align                  0.5 px alignment sweep at all 9 sizes
//   node tests/ui/system.mjs align-system           0.5 px alignment sweep on System at all 9 sizes
//   node tests/ui/system.mjs align-machine          0.5 px alignment sweep on Machine at all 9 sizes
//   node tests/ui/system.mjs first-paint            first paint with a delayed stylesheet on both routes
//   node tests/ui/system.mjs behavior               fixture gate, R1-R6, D2, D44, never-blank, escaping
//   node tests/ui/system.mjs readings               certificate/reboot states, boot marks, 390px offline edge
import { compactFrameProbe, compactTouchLayout } from './compact-layout.mjs';
import { execFileSync } from 'node:child_process';
import { createServer, request as httpRequest } from 'node:http';
import { createInterface } from 'node:readline';
import { mkdirSync, readFileSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  FIXTURE_CLOCK, FIXTURE_ENV_VAR, FIXTURE_VERSION, REPO_ROOT, STATIC_DIR,
  attachPageDiagnostics, chromiumExecutable, createGuardedContext, fixtureGateStatus,
  frozenClockScript, isRegularFile, loadPlaywright, requireFixtureOptIn, waitForPageReady,
} from './harness.mjs';

const HERE = dirname(fileURLToPath(import.meta.url));
const FIXTURES_DIR = join(REPO_ROOT, 'tests', 'fixtures', 'ui-v3');
const FX = JSON.parse(readFileSync(join(FIXTURES_DIR, 'fixtures.json'), 'utf8'));
const REF_INDEX = JSON.parse(readFileSync(join(FIXTURES_DIR, 'index.json'), 'utf8'));

export const SCREENS = Object.freeze([
  [3440, 1440], [2560, 1440], [1920, 1080], [1440, 900],
  [1024, 768], [768, 1024], [750, 665], [411, 793], [390, 844],
]);
const TOUCH = [390, 411, 750, 768];
const MIME = { '.css': 'text/css; charset=utf-8', '.js': 'text/javascript; charset=utf-8', '.svg': 'image/svg+xml', '.woff2': 'font/woff2' };
const OWNER_HINTS = {
  'dev/release': ['A reviewed release is waiting to be installed.', 'sudo omctl host update plan'],
  'relay/token': ['Telegram rejects the bot token; store the current one.', 'sudo omctl host hermes telegram apply'],
};
const FIXTURE_FINDING_LABELS = {
  'dev/release': 'installed release',
  'edge/reboot-pending': 'reboot for a new kernel',
  'dev/disk:/home': 'disk space on /home',
  'edge/certificate': 'wildcard certificate',
  'edge/tls-renewal': 'certificate renewal timer',
  'edge/nginx': 'nginx service',
};

function chinaHmToEpoch(hm) {
  const [hh, mm] = String(hm).split(':').map(Number);
  return Date.parse(`2026-12-03T${String(hh).padStart(2, '0')}:${String(mm).padStart(2, '0')}:00+08:00`) / 1000;
}

// Build on-request /api/system fixture payloads matching kit/lib/om_browser_ui/system_view.py and v3.2.4 fixtures.json.
export function buildSystemPayload({ variant = 'default' } = {}) {
  const GiB = 1024 ** 3;
  const MiB = 1024 ** 2;
  const epoch1618 = FIXTURE_CLOCK.epochMs / 1000;
  const epoch1614 = chinaHmToEpoch(FX.findings.as_of);
  const epoch1404 = chinaHmToEpoch('14:04');

  const devFx = FX.system.nodes.find(n => n.id === 'dev');

  const fxFindingsItems = FX.findings.items.map(it => {
    const label = FIXTURE_FINDING_LABELS[it.key];
    const row = {
      key: it.key,
      level: it.level,
      detail: it.detail,
      words: it.detail ? label + ' · ' + it.detail : label,
      judged_at: chinaHmToEpoch(it.judged),
    };
    if (it.key === 'dev/release' && it.level === 'WARN') {
      row.detail = 'CHECKOUT_NEWER ' + it.detail;
      row.hint = OWNER_HINTS['dev/release'][0];
      row.command = OWNER_HINTS['dev/release'][1];
    }
    return row;
  });
  fxFindingsItems.push({
    key: 'dev/reboot-pending', level: 'PASS', detail: 'running the installed kernel',
    words: 'reboot for a new kernel · running the installed kernel', judged_at: epoch1614,
  });

  const doc = {
    snapshot_at: epoch1618,
    tailnet: {
      checked: true,
      nodes: {
        dev: { checked: true, online: true, last_seen: epoch1618 },
        edge: { checked: true, online: true, last_seen: epoch1618 },
        'laptop-1': { checked: true, online: true, last_seen: epoch1618 },
        'laptop-2': { checked: true, online: false, last_seen: epoch1404 },
        fold: { checked: true, online: true, last_seen: epoch1618 },
      },
    },
    releases: {
      available: true,
      dev: devFx.release,
      orca: devFx.orca,
      edge: '0.1.3',
      edge_at: epoch1614,
    },
    agents: {
      available: true,
      working: 8,
    },
    memory: {
      checked: true,
      memory_bytes: {
        MemTotal: Math.round(62 * GiB),
        MemAvailable: Math.round((62 - 24.8) * GiB),
        MemFree: Math.round((62 - 24.8 - 16.4) * GiB),
        Cached: Math.round(16.4 * GiB),
        Buffers: 0,
      },
    },
    pressure: {
      cpu: { checked: true, some_avg60: 4.0, full_avg60: null },
      memory: { checked: true, some_avg60: 1.4, full_avg60: 0.0 },
      io: { checked: true, some_avg60: 2.8, full_avg60: 0.0 },
    },
    load: {
      checked: true,
      values: [1.2, 1.1, 0.9],
    },
    disks: {
      '/': {
        status: 'ok', mount: '/',
        total_bytes: Math.round(78 * GiB),
        used_bytes: Math.round(78 * 0.45 * GiB),
        free_bytes: Math.round(78 * 0.55 * GiB),
        used_percent: 45.0, level: 'PASS',
      },
      '/home': {
        status: 'ok', mount: '/home',
        total_bytes: Math.round(610 * GiB),
        used_bytes: Math.round(610 * 0.46 * GiB),
        free_bytes: Math.round(610 * 0.54 * GiB),
        used_percent: 46.0, level: 'PASS',
      },
      '/boot': {
        status: 'ok', mount: '/boot',
        total_bytes: Math.round(1 * GiB),
        used_bytes: Math.round(51 * MiB),
        free_bytes: Math.round(973 * MiB),
        used_percent: 5.0, level: 'PASS',
      },
    },
    previews: {
      available: true,
      count: 4,
      running_count: 4,
      expired_count: 0,
      failed_count: 0,
      truncated: false,
      omitted: 0,
    },
    monitor_findings: {
      available: true,
      status: 'complete',
      reason: '',
      sweep_at: epoch1614,
      items: fxFindingsItems,
      omitted: 0,
      incomplete: false,
    },
  };

  if (variant === 'machine-layout') {
    // Calm v3.2.14 Machine Care reference: the v3.2.4 readings plus the
    // pressure rule, forecasts, memory breakdown, and owner-readable space scan.
    doc.previews = {
      available: true, count: 0, running_count: 0, expired_count: 0, failed_count: 0, truncated: false, omitted: 0,
    };
    doc.monitor_findings = {
      available: true,
      status: 'complete',
      reason: '',
      sweep_at: epoch1614,
      items: [
        { key: 'dev/disk:/', level: 'PASS', detail: '45.0% used (43.00 GiB free)', words: 'disk space on / · 45.0% used (43.00 GiB free)', judged_at: epoch1614 },
        { key: 'dev/disk:/home', level: 'PASS', detail: '46.0% used (329.00 GiB free)', words: 'disk space on /home · 46.0% used (329.00 GiB free)', judged_at: epoch1614 },
        { key: 'dev/disk:/boot', level: 'PASS', detail: '5.0% used (0.95 GiB free)', words: 'disk space on /boot · 5.0% used (0.95 GiB free)', judged_at: epoch1614 },
        { key: 'edge/certificate', level: 'PASS', detail: '', words: 'wildcard certificate', judged_at: chinaHmToEpoch('16:12') },
        { key: 'dev/pressure:memory', level: 'PASS', judged_at: epoch1614,
          detail: 'some avg60=1.40%, full avg60=0.00%', words: 'memory pressure · some avg60=1.40%, full avg60=0.00%' },
      ],
      omitted: 0,
      incomplete: false,
    };
    const machine = FX.machine;
    const { folders, files, mount } = machine.spaceScan;
    const other = folders.find(folder => folder.label === 'Other folders');
    const topFolders = folders.filter(folder => folder !== other).map(({ label, path, sub, bytes, collapsed }) => {
      const children = Number(sub.match(/^([0-9]+) subfolders?$/)?.[1] ?? 0);
      return { label, path, bytes, collapsed: collapsed === true,
        children: Array.from({ length: children }, (_, i) => ({ label: `Folder ${i + 1}`, bytes: 0 })) };
    });
    const section = (value, fields) => ({
      available: true, status: 'complete', cadence_s: 300, sampled_at: chinaHmToEpoch(machine.sampledHM),
      items: value.items, other_bytes: value.otherBytes, ...fields,
    });
    const homeScan = {
      available: true, status: 'complete', mount, scope: machine.spaceScan.mountNote,
      scanned_at: chinaHmToEpoch(machine.scannedHM),
      skipped_podman: true, skipped_virtual: true, folders: topFolders, files,
      other_folders_bytes: other.bytes, other_folders_count: Number(other.sub.match(/^[0-9]+/)[0]),
    };
    doc.pressure.cpu.full_avg60 = 0;
    doc.storage = {
      available: true, status: 'complete', sweep_at: epoch1614,
      disk_forecast: { '/': { status: 'steady' }, '/home': { status: 'ok', days_to_full: 18 },
        '/boot': { status: 'steady' } },
      memory_services: section(machine.memoryServices, { total_groups: machine.memoryServices.totalGroups,
        other_count: machine.memoryServices.otherCount }),
      memory_tools: section(machine.memoryTools, { other_procs: machine.memoryTools.otherProcs }),
      space_scan: {
        ...homeScan,
        mounts: { [mount]: homeScan, '/': { available: true, status: 'complete', mount: '/' } },
      },
    };
  }

  if (variant === 'degraded') {
    doc.tailnet = {
      checked: false,
      nodes: Object.fromEntries(['dev', 'edge', 'laptop-1', 'laptop-2', 'fold'].map(k => [k, { checked: false, online: null, last_seen: null }])),
    };
    doc.releases = { available: false, dev: null, orca: null, edge: null, edge_at: null };
    doc.agents = { available: false, working: null };
    doc.previews = { available: false, running_count: null };
    doc.monitor_findings = { available: false, status: 'stale', reason: 'stale', sweep_at: null, items: [], omitted: 0, incomplete: false };
    doc.pressure.memory = { checked: false, some_avg60: null, full_avg60: null };
    doc.disks['/home'] = { status: 'not_collected', mount: '/home' };
  }

  if (variant === 'home-part-of-root') {
    doc.disks['/home'] = { status: 'part_of_root', mount: '/home' };
    doc.monitor_findings.items = doc.monitor_findings.items.filter(it => it.key !== 'dev/disk:/home');
  }

  if (variant === 'findings-missing') {
    doc.monitor_findings = { available: false, status: 'missing', reason: 'missing', sweep_at: null, items: [], omitted: 0, incomplete: false };
  }

  if (variant === 'findings-stale') {
    doc.monitor_findings = { available: false, status: 'stale', reason: 'stale', sweep_at: epoch1614 - 900, items: [], omitted: 0, incomplete: false };
  }

  if (variant === 'findings-malformed') {
    doc.monitor_findings = { available: false, status: 'malformed', reason: 'malformed', sweep_at: null, items: [], omitted: 0, incomplete: false };
  }

  if (variant === 'findings-oversized') {
    doc.monitor_findings = { available: true, status: 'oversized', reason: 'oversized', sweep_at: epoch1614, items: [], omitted: 120, incomplete: true };
  }

  if (variant === 'findings-partial') {
    doc.monitor_findings = {
      available: true, status: 'partial', reason: 'incomplete', sweep_at: epoch1614,
      items: [{ key: 'edge/certificate', level: 'PASS', detail: '', words: 'wildcard certificate', judged_at: epoch1614 }],
      omitted: 2, incomplete: true,
    };
  }

  if (variant === 'findings-empty') {
    doc.monitor_findings = { available: true, status: 'complete', reason: '', sweep_at: epoch1614, items: [], omitted: 0, incomplete: false };
  }

  if (variant === 'findings-clear') {
    doc.monitor_findings = {
      available: true, status: 'complete', reason: '', sweep_at: epoch1614,
      items: [
        { key: 'edge/certificate', level: 'PASS', detail: '', words: 'wildcard certificate', judged_at: epoch1614 },
        { key: 'edge/tls-renewal', level: 'PASS', detail: 'active', words: 'certificate renewal timer · active', judged_at: epoch1614 },
        { key: 'edge/nginx', level: 'PASS', detail: 'active', words: 'nginx service · active', judged_at: epoch1614 },
        { key: 'dev/disk:/', level: 'PASS', detail: '45.0% used', words: 'disk space on / · 45.0% used', judged_at: epoch1614 },
      ],
      omitted: 0, incomplete: false,
    };
  }

  if (variant === 'findings-checkout-older') {
    doc.monitor_findings = {
      available: true, status: 'complete', reason: '', sweep_at: epoch1614,
      items: [
        {
          key: 'dev/release', level: 'INFO',
          detail: 'CHECKOUT_OLDER (installed 5.0.208, checkout 5.0.207)',
          words: 'installed release · CHECKOUT_OLDER (installed 5.0.208, checkout 5.0.207)',
          judged_at: epoch1614,
          // Deliberately include a bogus hint/command to prove client boundary gate strips it for INFO / non-CHECKOUT_NEWER.
          hint: 'A reviewed release is waiting to be installed.',
          command: 'sudo omctl host update plan',
        },
        { key: 'secrets/status', level: 'UNKNOWN', detail: 'not observed: probe unavailable', words: 'secrets status · not observed: probe unavailable', judged_at: epoch1614 },
        { key: 'edge/certificate', level: 'PASS', detail: '', words: 'wildcard certificate', judged_at: epoch1614 },
      ],
      omitted: 0, incomplete: false,
    };
  }

  if (variant === 'ram-overlap') {
    doc.memory = {
      checked: true,
      memory_bytes: {
        MemTotal: Math.round(64 * GiB),
        MemAvailable: Math.round(30 * GiB),
        MemFree: Math.round(10 * GiB),
        Cached: Math.round(26 * GiB),
        Buffers: Math.round(2 * GiB),
      },
    };
  }

  if (variant === 'hostile') {
    const hostile = '<img src=x onerror="window.__pwn=1">&"quote"';
    doc.monitor_findings.items.push(
      { key: 'relay/token', level: 'FAIL', detail: hostile, words: 'token · ' + hostile, judged_at: epoch1614, hint: hostile, command: hostile },
      { key: 'dev/disk:/', level: 'WARN', detail: hostile, words: 'disk space on / · ' + hostile, judged_at: epoch1614 },
    );
  }

  return doc;
}

function renderPages() {
  const code = [
    'import json, pathlib, sys',
    'root = pathlib.Path(sys.argv[1])',
    'sys.path.insert(0, str(root / "kit/lib"))',
    'from om_browser_ui import server, web',
    'assets = server.Assets()',
    'if assets.static(assets.prefix + "app/om-site.js") is None:',
    '    raise SystemExit("System proof requires the served renovation template")',
    'pages = {path: assets.page(name, "fixture-csrf", "owner@example.com", path=path).decode()',
    '         for path, name in server.SYSTEM_ROUTES.items()}',
    'csp = dict(web.security_headers({"origin": ""}))["Content-Security-Policy"]',
    'print(json.dumps({"pages": pages, "prefix": assets.prefix, "csp": csp}))',
  ].join('\n');
  return JSON.parse(execFileSync('python3', ['-I', '-c', code, REPO_ROOT], { encoding: 'utf8' }));
}

export async function startServer({ env = process.env, port = 0, variant = 'default', deployment = null } = {}) {
  let payload = buildSystemPayload({ variant });
  let stopAvailable = true;
  let boardSnapshot = 'fresh';
  const rendered = renderPages();
  const { csp } = rendered;
  const escapeAttr = value => value.replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  const pages = deployment
    ? Object.fromEntries(Object.entries(rendered.pages).map(([route, body]) => [
      route,
      body.replace(
        /<meta name="om-deployment" content="[^"]*">/,
        `<meta name="om-deployment" content="${escapeAttr(JSON.stringify(deployment))}">`,
      ),
    ]))
    : rendered.pages;
  const hits = [];
  let kitSheet = null;
  let heldApi = null;
  let failNextApi = false;
  let latencyStreamBody = 'retry: 60000\n: keepalive\n\n';

  const send = (res, status, type, body, extra = {}) => {
    res.writeHead(status, { 'Content-Type': type, 'Cache-Control': 'no-store', ...extra });
    res.end(body);
  };

  const server = createServer((req, res) => {
    const url = new URL(req.url || '/', 'http://127.0.0.1');
    hits.push({ method: req.method, path: url.pathname, query: url.search, csrf: req.headers['x-om-csrf'] || '' });

    const gate = () => {
      const g = requireFixtureOptIn(req.url || '/', env);
      if (!g.allowed) send(res, g.status, 'text/plain', g.error + '\n');
      return g.allowed;
    };

    if (Object.hasOwn(pages, url.pathname)) {
      if (gate()) send(res, 200, 'text/html; charset=utf-8', pages[url.pathname], { 'Content-Security-Policy': csp });
      return;
    }
    if (url.pathname === '/api/status' || url.pathname === '/api/om' && ['now', 'board'].includes(url.searchParams.get('view'))) {
      if (!fixtureGateStatus(env).allowed || req.headers['x-om-csrf'] !== 'fixture-csrf') {
        return send(res, 403, 'application/json', '{"error":"fixture refused"}');
      }
      const board = {
        agents: Array.from({ length: payload.agents.working }, () => ({ status: 'working' })),
        build: [{ ...(variant === 'machine-layout' ? {} : { previews_count: payload.previews?.running_count }), needs_you: {
          coverage: 'complete',
          cards: FX.needsYou.cards.map(row => ({ kind: 'decision', title: row.title, from: row.plan,
            opened_at: FIXTURE_CLOCK.epochMs / 1000 - 3600 })),
          posts: FX.needsYou.posts,
        } }],
      };
      const doc = url.pathname === '/api/status'
        ? { stop_control: { available: stopAvailable, stopped: false } }
        : { board: boardSnapshot === 'unavailable' ? null : board, snapshot: boardSnapshot };
      return send(res, 200, 'application/json', JSON.stringify({ ok: true, ...doc }));
    }
    if (url.pathname === '/api/om/comms/stream' && url.search === '?scope=links') {
      res.writeHead(200, {
        'Content-Type': 'text/event-stream; charset=utf-8',
        'Cache-Control': 'no-store',
        'X-Content-Type-Options': 'nosniff',
      });
      res.end(latencyStreamBody);
      return;
    }
    if (url.pathname === '/api/system') {
      if (!fixtureGateStatus(env).allowed) return send(res, 403, 'application/json', '{"error":"fixture refused"}');
      if (req.headers['x-om-csrf'] !== 'fixture-csrf') return send(res, 403, 'application/json', '{"error":"csrf"}');
      const machineOnly = url.search === '?view=machine';
      if (url.search && !machineOnly) return send(res, 400, 'application/json', '{"error":"unexpected query"}');
      const sendSnapshot = () => {
        const { tailnet, releases, ...local } = payload;
        send(res, 200, 'application/json', JSON.stringify(machineOnly ? local : payload));
      };
      if (failNextApi) {
        failNextApi = false;
        return send(res, 500, 'application/json', '{"error":"boom"}');
      }
      if (heldApi) {
        const g = heldApi;
        heldApi = null;
        g.markRequested();
        g.held.then(nextDoc => {
          if (nextDoc) payload = nextDoc;
          if (!res.destroyed) sendSnapshot();
        });
        return;
      }
      return sendSnapshot();
    }

    const m = /^\/static\/[0-9a-f]+\/app\/(.+)$/.exec(url.pathname);
    if (m && !m[1].includes('..')) {
      const target = resolve(STATIC_DIR, m[1]);
      if (target.startsWith(STATIC_DIR + '/') && isRegularFile(target)) {
        const serveAsset = () => send(res, 200, MIME[target.slice(target.lastIndexOf('.'))] || 'application/octet-stream',
          readFileSync(target));
        if (m[1] === 'om-ui.css' && kitSheet) {
          const gateObj = kitSheet;
          kitSheet = null;
          gateObj.markRequested();
          gateObj.held.then(() => { if (!res.destroyed) serveAsset(); });
          return;
        }
        return serveAsset();
      }
    }
    send(res, 404, 'text/plain', 'Not found\n');
  });

  await new Promise((ok, bad) => { server.once('error', bad); server.listen(port, '127.0.0.1', ok); });
  const baseUrl = `http://127.0.0.1:${server.address().port}`;
  return {
    baseUrl,
    hits,
    setPayload: next => { payload = next; },
    setStopAvailable: value => { stopAvailable = value; },
    setBoardSnapshot: value => { boardSnapshot = value; },
    holdKitSheet: () => {
      let release, markRequested;
      const held = new Promise(resolve => { release = resolve; });
      const requested = new Promise(resolve => { markRequested = resolve; });
      kitSheet = { held, markRequested };
      return { requested, release };
    },
    holdNextSnapshot: () => {
      let release, markRequested;
      const held = new Promise(resolve => { release = resolve; });
      const requested = new Promise(resolve => { markRequested = resolve; });
      heldApi = { held, markRequested };
      return { requested, release };
    },
    failNextSnapshot: () => { failNextApi = true; },
    setLatencyEvents: events => {
      latencyStreamBody = 'retry: 60000\n' + events.map(([name, doc]) => `event: ${name}\ndata: ${JSON.stringify(doc)}\n\n`).join('');
    },
    close: () => new Promise(r => {
      if (typeof server.closeAllConnections === 'function') server.closeAllConnections();
      server.close(() => r());
    }),
  };
}

async function openPage(browser, baseUrl, [w, h], path) {
  const touch = TOUCH.includes(w), violations = [];
  const ctx = await createGuardedContext(browser, baseUrl, {
    viewport: { width: w, height: h },
    colorScheme: 'dark',
    reducedMotion: 'reduce',
    hasTouch: touch,
    isMobile: touch,
    deviceScaleFactor: 1,
  }, { onViolation: m => violations.push(m) });
  await ctx.addInitScript(frozenClockScript(FIXTURE_CLOCK));
  const page = await ctx.newPage();
  const diag = attachPageDiagnostics(page, { originViolations: violations });
  await page.goto(baseUrl + path, { waitUntil: 'load', timeout: 30000 });
  await waitForPageReady(page);
  return { ctx, page, diag };
}

function sourceBetween(src, start, end, label) {
  const begin = src.indexOf(start);
  const close = src.indexOf(end, begin + start.length);
  if (begin < 0 || close < 0) throw new Error('could not extract pinned ' + label);
  return src.slice(begin + start.length, close);
}

function alignSweepSource() {
  const src = readFileSync(join(HERE, 'align-check.mjs'), 'utf8');
  const startKey = 'const SWEEP = ';
  const endKey = '\n// C25/C26 calibration:';
  const a = src.indexOf(startKey), b = src.indexOf(endKey, a);
  if (a < 0 || b < 0) throw new Error('align-check.mjs changed: cannot find SWEEP');
  return src.slice(a + startKey.length, b).trim().replace(/;$/, '');
}

async function readAlignBoxes(cdp, root, tags) {
  const pseudo = [], fields = [];
  for (const t of tags) {
    if (t.f) {
      const { nodeId } = await cdp.send('DOM.querySelector', { nodeId: root.nodeId, selector: `[data-c25f="${t.f}"]` });
      if (!nodeId) continue;
      try {
        const { node } = await cdp.send('DOM.describeNode', { nodeId, depth: -1, pierce: true });
        const ed = (node.shadowRoots?.[0]?.children || []).find(x => x.nodeName === 'DIV');
        if (!ed) continue;
        const q = (await cdp.send('DOM.getBoxModel', { backendNodeId: ed.backendNodeId })).model.content;
        const ids = (await cdp.send('DOM.pushNodesByBackendIdsToFrontend', { backendNodeIds: [ed.backendNodeId] })).nodeIds;
        const lh = (await cdp.send('CSS.getComputedStyleForNode', { nodeId: ids[0] })).computedStyle.find(x => x.name === 'line-height')?.value;
        fields.push({ i: t.f, top: Math.min(q[1], q[3]), bottom: Math.max(q[5], q[7]), lh });
      } catch { /* not rendered */ }
      continue;
    }
    const { nodeId } = await cdp.send('DOM.querySelector', { nodeId: root.nodeId, selector: `[data-c25="${t.i}"]` });
    if (!nodeId) continue;
    const { node } = await cdp.send('DOM.describeNode', { nodeId, depth: 0 });
    const pe = (node.pseudoElements || []).find(x => x.pseudoType === t.ps);
    if (!pe) continue;
    try {
      const { model } = await cdp.send('DOM.getBoxModel', { backendNodeId: pe.backendNodeId });
      const q = model.content;
      pseudo.push({ ...t, left: Math.min(q[0], q[6]), top: Math.min(q[1], q[3]), bottom: Math.max(q[5], q[7]) });
    } catch { /* not rendered */ }
  }
  return { pseudo, fields };
}

function pinnedLayoutSources() {
  const layout = readFileSync(join(HERE, 'layout-check.mjs'), 'utf8');
  const checker = readFileSync(join(HERE, 'run-checkers.mjs'), 'utf8');
  const i8 = sourceBetween(layout, '{ let badges = 0, parts = 0, maxW = 0, timed = 0;',
    '        const wrong = new Set(inVp(', 'I8 rendered badge and text run checks');
  const i11 = sourceBetween(checker, 'const i11 = await page.evaluate(', ", { isKitScope: scope === 'kit', compact });", 'I11 measurements')
    .replaceAll('#app .vp', '[data-page-root].vp');
  const current = readFileSync(join(HERE, 'layout-check-v3.2.14.mjs'), 'utf8');
  const pageChecks = sourceBetween(current, "const HINT_KEYS = ['relay/custody'", "        if (k === 'previews')", 'S1–S3 and M1');
  const pageRules = pageChecks.slice(pageChecks.indexOf("        if (k === 'system' || k === 'machine')"));
  const hintKeys = pageChecks.slice(0, pageChecks.indexOf(';'));
  if (!pageRules.startsWith('        if (k ===') || !hintKeys.includes('admin/store')) throw new Error('pinned v3.2.14 Machine Care rules changed');
  return { i8, i11, pageRules, hintKeys: "['relay/custody'" + hintKeys };
}

// ---- 1. Layout (V1-V4, I8/I11, S1-S3, M1) and exact page count across all 9 sizes ----
export async function runLayout(kinds = ['system', 'machine']) {
  const faults = [], checked = [];
  const { chromium } = loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  const trusted = { ...process.env, [FIXTURE_ENV_VAR]: 'test' };
  const srv = await startServer({ env: trusted });
  const fixtureQuery = `?fixture=${FIXTURE_VERSION}`;
  const frameProbe = compactFrameProbe();
  const pinned = pinnedLayoutSources();
  const VPH = Object.fromEntries(SCREENS);
  const routes = [
    { name: 'system', url: '/system/forge', variant: 'default' },
    { name: 'machine', url: '/system/machine', variant: 'machine-layout' },
  ].filter(r => kinds.includes(r.name));

  try {
    for (const rt of routes) {
      srv.setPayload(buildSystemPayload({ variant: rt.variant }));
      for (const screen of SCREENS) {
        const [w, h] = screen, label = `${rt.name}-${w}x${h}`, touch = TOUCH.includes(w);
        const { ctx, page, diag } = await openPage(browser, srv.baseUrl, screen, rt.url + fixtureQuery);
        try {
          const res = await page.evaluate(({ touch, fid, w }) => {
            const vp = document.querySelector('[data-page-root]');
            document.body.dataset.frame = fid;
            if (vp) vp.dataset.w = String(w);
            const out = { faults: [], pages: document.querySelectorAll('[data-page-root] > .page').length };
            const bar = vp?.querySelector(':scope > .page > .utb');
            if (!bar) out.faults.push('missing top bar');
            else {
              const bh = Math.round(bar.getBoundingClientRect().height);
              if (bh !== 40) out.faults.push(`top bar height ${bh} != 40`);
              if (bar.querySelectorAll('.utb-ctl-dd').length !== 1 || bar.querySelectorAll('.utb-stop:not(:disabled)').length !== 1) {
                out.faults.push('Controller-backed top bar controls missing');
              }
              if (bar.querySelectorAll('.utb-more').length !== 1) {
                out.faults.push('shared top bar More control missing');
              }
            }
            const sysTab = vp?.querySelector('.sub-tabs a.sub-tab[href="/system"]');
            if (!sysTab) out.faults.push('R5 System tab missing or wrong href');
            else if (sysTab.querySelector('.cnt')) out.faults.push('R5 System tab must have no badge');
            if (document.documentElement.scrollWidth > window.innerWidth + 1) {
              out.faults.push(`sideways overflow ${document.documentElement.scrollWidth} > ${window.innerWidth}`);
            }

            // Page-specific sizes augment the pinned kit predicates below.
            const vis = e => e.getBoundingClientRect().width > 0
              && e.getBoundingClientRect().height > 0 && getComputedStyle(e).visibility !== 'hidden';
            for (const [selector, want] of [
              ['.btn.sm', 22], ['.sub-tab', 24],
            ]) {
              for (const e of vp.querySelectorAll(selector)) {
                if (!vis(e)) continue;
                const r = e.getBoundingClientRect();
                if (Math.abs(r.height - want) > 0.5 || (e.matches('.ibtn') && Math.abs(r.width - want) > 0.5)) {
                  out.faults.push('I11 ' + selector + ' wrong drawn size ' + r.width + '×' + r.height);
                }
              }
            }
            for (const icon of vp.querySelectorAll('[data-sys-refresh] > .ic, [data-sys-close] > .ic, [data-copy-cmd] > .ic')) {
              const r = icon.getBoundingClientRect();
              if (vis(icon) && (Math.abs(r.width - 12) > 0.5 || Math.abs(r.height - 12) > 0.5)) {
                out.faults.push('I11 page control icon is ' + r.width + '×' + r.height + ', expected 12×12');
              }
            }
            if (/\b\d+ behind\b/.test(vp.textContent)) out.faults.push('D2 "N behind" count');
            return out;
          }, { touch, fid: `${rt.name}.${w}`, w });

          const design = await page.evaluate(`(() => {
            const r = document.querySelector('[data-page-root]');
            const pageEl = r.querySelector('.page');
            const k = ${JSON.stringify(rt.name)};
            const id = ${JSON.stringify(label)};
            const t = pageEl.textContent.replace(/\\s+/g, ' ');
            const out = { faults: [], counts: { findings: 0, judged: 0, ownerCmds: 0 } };
            const F = out.faults, faults = F, HINT_KEYS = ${pinned.hintKeys};
            const R = e => e.getBoundingClientRect();
            const vis = e => { const box = R(e); return box.width > 0 && box.height > 0; };
            const inVp = sel => [...r.querySelectorAll(sel)];
            const fidOf = () => id;
            let badges = 0, parts = 0, maxW = 0, timed = 0;
            ${pinned.i8}
            ${pinned.pageRules}
            return out;
          })()`);
          if (rt.name === 'system' && design.counts.ownerCmds === 0) faults.push(`${label}: S3 expected an owner command`);
          const i11 = await page.evaluate(`(${pinned.i11})({ isKitScope: false, compact: true })`);
          if (!(i11.seen[touch ? 'touch' : 'mouse']['.btn.sm'] > 0)) faults.push(`${label}: I11 measured no small page controls`);

          if (touch) {
            const compact = await compactTouchLayout(page, { root: '[data-page-root]' });
            if (!compact.n.controls) faults.push(label + ': no touch controls measured');
            faults.push(...compact.faults);
          }

          const v3 = await page.evaluate(`(${frameProbe})({ rootSel: 'body', compact: true, VPH: ${JSON.stringify(VPH)} })`);
          if (res.pages !== 1) faults.push(`${label}: expected 1 page, got ${res.pages}`);
          if (v3.n.frames !== 1) faults.push(`${label}: v3Check saw ${v3.n.frames} frames, expected 1`);
          for (const f of res.faults) faults.push(`${label}: ${f}`);
          faults.push(...design.faults, ...i11.faults.map(f => `${label}: ${f}`));
          for (const f of v3.faults) faults.push(`${label}: ${f}`);
          for (const d of diag.all()) faults.push(`${label}: ${d}`);
          checked.push({ label, pages: res.pages, elements: v3.n.elements });
          if (w === 1440) {
            if (rt.name === 'machine') {
              const clipped = await page.evaluate(`(() => {
                const label = [...document.querySelectorAll('.mem-row .mn')].find(el =>
                  getComputedStyle(el).textOverflow === 'ellipsis' && el.scrollWidth > el.clientWidth + 1);
                if (!label || label.getAttribute('data-tip') !== label.textContent.trim()) return false;
                const tip = label.getAttribute('data-tip');
                label.removeAttribute('data-tip');
                try {
                  const result = (${frameProbe})({ rootSel: 'body', compact: true, VPH: ${JSON.stringify(VPH)} });
                  return result.faults.some(f => f.includes('V2 text clipped') && f.includes(label.textContent));
                } finally {
                  label.setAttribute('data-tip', tip);
                }
              })()`);
              if (!clipped) faults.push(`${label}: V2 did not reject a truncated service name without its full-text tooltip`);
            }
            await page.locator('[data-sys-refresh]').evaluate(e => {
              e.style.height = (e.getBoundingClientRect().height + 1) + 'px';
            });
            const mutated = await page.evaluate(`(${pinned.i11})({ isKitScope: false, compact: true })`);
            if (!mutated.faults.some(f => f.includes('I11') && f.includes('Refresh') && f.includes('23.0'))) {
              faults.push(`${label}: I11 accepted a 1px Refresh regression: ${JSON.stringify(mutated.faults)}`);
            } else checked.at(-1).refreshRegression = 'rejected';
          }
        } finally {
          await ctx.close();
        }
      }
    }
  } finally {
    await browser.close();
    await srv.close();
  }
  const uniqueRoutes = new Set(routes.map(r => r.name)).size;
  return { faults, report: { routes: uniqueRoutes, screensChecked: checked.length, checked, faults: faults.length } };
}

// ---- 2. 0.5 px alignment sweep on served pages across all 9 sizes ----
export async function runAlign(kinds = ['system', 'machine']) {
  const faults = [], summary = {};
  const { chromium } = loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  const trusted = { ...process.env, [FIXTURE_ENV_VAR]: 'test' };
  const srv = await startServer({ env: trusted });
  const fixtureQuery = `?fixture=${FIXTURE_VERSION}`;
  const sweepSrc = alignSweepSource();
  const routeFor = {
    system: { url: '/system/forge', variant: 'default' },
    machine: { url: '/system/machine', variant: 'machine-layout' },
  };

  try {
    for (const kind of kinds) {
      srv.setPayload(buildSystemPayload({ variant: routeFor[kind].variant }));
      let totalControls = 0;
      for (const screen of SCREENS) {
        const [w, h] = screen, label = `${kind}-${w}x${h}`;
        const { ctx, page, diag } = await openPage(browser, srv.baseUrl, screen, routeFor[kind].url + fixtureQuery);
        try {
          await page.evaluate(({ fid, w }) => {
            document.documentElement.id = 'app';
            document.body.dataset.frame = fid;
            const vp = document.querySelector('[data-page-root]');
            if (vp) vp.dataset.w = String(w);
          }, { fid: `${kind}.${w}`, w });

          const sweep = o => page.evaluate(`(${sweepSrc})(${JSON.stringify(o || {})})`);
          const cdp = await page.context().newCDPSession(page);
          await cdp.send('DOM.enable');
          await cdp.send('CSS.enable');
          const { root } = await cdp.send('DOM.getDocument', { depth: 0 });
          const tags = await sweep({ mode: 'tag' });
          const { pseudo, fields } = await readAlignBoxes(cdp, root, tags);
          const r = await sweep({ pseudo, fields, tol: 0.5 });

          const { nodeId } = await cdp.send('DOM.querySelector', { nodeId: root.nodeId, selector: 'section.panel .hd-l' });
          const { fonts } = nodeId ? await cdp.send('CSS.getPlatformFontsForNode', { nodeId }) : { fonts: [] };
          await cdp.detach();

          const usedFont = fonts.sort((a, b) => b.glyphCount - a.glyphCount)[0]?.familyName || 'unknown';
          if (usedFont !== REF_INDEX.font.used) {
            faults.push(`align ${label}: font ${usedFont} != ${REF_INDEX.font.used}`);
          }
          totalControls += r.rows.length;
          for (const f of r.faults) faults.push(`align ${label}: ${f}`);
          for (const m of r.model) faults.push(`align ${label}: model: ${m}`);
          for (const d of diag.all()) faults.push(`align ${label}: ${d}`);
        } finally {
          await ctx.close();
        }
      }
      summary[kind] = { screens: SCREENS.length, controls: totalControls };
      if (totalControls < 50) faults.push(`align ${kind} checked only ${totalControls} controls (expected >= 50)`);
    }
  } finally {
    await browser.close();
    await srv.close();
  }
  return { faults, report: { summary, faults: faults.length } };
}

// ---- 4. First paint with delayed stylesheet on served pages ----
export async function runFirstPaint() {
  const srv = await startServer({ env: { ...process.env, [FIXTURE_ENV_VAR]: 'test' } });
  const { chromium } = loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  const faults = [];
  const routes = ['/system/forge', '/system/machine'];
  try {
    for (const path of routes) {
      const violations = [];
      const ctx = await createGuardedContext(browser, srv.baseUrl, {
        viewport: { width: 411, height: 793 }, isMobile: true, hasTouch: true, colorScheme: 'dark',
      }, { onViolation: msg => violations.push(msg) });
      const page = await ctx.newPage();
      const diag = attachPageDiagnostics(page, { originViolations: violations });
      const { requested, release } = srv.holdKitSheet();
      try {
        await page.goto(srv.baseUrl + path + '?fixture=' + FIXTURE_VERSION, { waitUntil: 'commit' });
        await Promise.race([requested, page.waitForLoadState('load').then(() => {
          throw new Error('Document loaded without requesting the kit sheet');
        })]);
        await page.locator('[data-page-root]').waitFor({ state: 'attached' });
        const before = await page.evaluate(async () => {
          await new Promise(resolve => setTimeout(resolve, 200));
          return performance.getEntriesByName('first-contentful-paint').length;
        });
        if (before) faults.push(path + ': content painted while the blocking kit stylesheet was held');
        release();
        await waitForPageReady(page);
        const after = await page.evaluate(() => {
          const sheet = [...document.querySelectorAll('head link[rel="stylesheet"]')]
            .find(link => link.href.endsWith('/om-ui.css'));
          return { styled: Boolean(sheet?.sheet?.cssRules.length), inline: document.querySelectorAll('style').length };
        });
        if (!after.styled || after.inline) faults.push(path + ': first render did not use only the served stylesheet');
        for (const d of diag.all()) faults.push(path + ': ' + d);
      } finally {
        release();
        await ctx.close();
      }
    }
  } finally {
    await browser.close();
    await srv.close();
  }
  return { faults, report: { routes: routes.length, faults: faults.length } };
}

// ---- 5. Behavior: fixture gate, R1-R6, D2, D44, never-blank, escaping ----
export async function runBehavior() {
  const faults = [], checks = {};
  const { chromium } = loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });

  // A. Fixture opt-in gate (fail closed without env or query)
  {
    const srvOff = await startServer({ env: { ...process.env, [FIXTURE_ENV_VAR]: '' } });
    try {
      const r1 = await fetch(srvOff.baseUrl + '/system?fixture=' + FIXTURE_VERSION);
      if (r1.status !== 403) faults.push(`fixture gate without env returned ${r1.status}, expected 403`);
    } finally {
      await srvOff.close();
    }
    const srvOn = await startServer({ env: { ...process.env, [FIXTURE_ENV_VAR]: 'test' } });
    try {
      const r2 = await fetch(srvOn.baseUrl + '/system');
      if (r2.status !== 400) faults.push(`fixture gate without query returned ${r2.status}, expected 400`);
      checks.fixtureGate = 'ok';
    } finally {
      await srvOn.close();
    }
  }

  const trusted = { ...process.env, [FIXTURE_ENV_VAR]: 'test' };
  const q = `?fixture=${FIXTURE_VERSION}`;

  try {
    // B. System page: R1, D2 (both versions no behind), R2 (zero timers), R5 (Dashboard bar, System tab, Close to /system, failed Refresh hides working count while keeping other fields)
    {
      const srv = await startServer({ env: trusted, variant: 'default' });
      try {
        const ctx = await createGuardedContext(browser, srv.baseUrl, {
          viewport: { width: 1440, height: 900 }, colorScheme: 'dark', reducedMotion: 'reduce',
        });
        await ctx.addInitScript(() => {
          window.__timerCalls = 0;
          const origInt = window.setInterval;
          window.setInterval = (...a) => { window.__timerCalls++; return origInt(...a); };
        });
        await ctx.addInitScript(frozenClockScript(FIXTURE_CLOCK));
        const page = await ctx.newPage();
        const diag = attachPageDiagnostics(page);

        // Open /system directly: no drawer open initially.
        await page.goto(srv.baseUrl + '/system' + q, { waitUntil: 'load' });
        await waitForPageReady(page);
        const directInfo = await page.evaluate(() => ({
          drawers: document.querySelectorAll('aside.drw').length,
          path: location.pathname,
          timers: window.__timerCalls,
          controlMenu: document.querySelectorAll('.utb-ctl-dd').length,
          stop: document.querySelectorAll('.utb-stop:not(:disabled)').length,
          moreBtns: document.querySelectorAll('.utb .utb-more').length,
          sysTabHref: document.querySelector('.sub-tabs a.sub-tab[href="/system"]')?.getAttribute('href') || '',
          sysTabBadge: document.querySelectorAll('.sub-tabs a.sub-tab[href="/system"] .cnt').length,
          workingText: document.querySelector('a.utb-ctl-main')?.textContent.trim() || '',
        }));
        if (directInfo.drawers !== 0) faults.push(`/system opened with ${directInfo.drawers} drawers, expected 0`);
        if (directInfo.timers !== 0) faults.push(`PoD#2: setInterval called ${directInfo.timers} times`);
        if (directInfo.controlMenu !== 1 || directInfo.stop !== 1) faults.push('Controller-backed top bar controls missing');
        if (directInfo.moreBtns !== 1) faults.push(`shared More button missing (${directInfo.moreBtns})`);
        if (directInfo.sysTabHref !== '/system' || directInfo.sysTabBadge !== 0) faults.push('R5: System tab invalid');
        if (!directInfo.workingText.includes('8 working')) faults.push(`working count missing: ${directInfo.workingText}`);

        srv.setBoardSnapshot('unavailable');
        try {
          await page.goto(srv.baseUrl + '/system' + q, { waitUntil: 'load' });
          await waitForPageReady(page);
          if (await page.locator('.sub-tabs a[href="/agents"] .cnt').count()) {
            faults.push('System must omit the Agents badge when the Workboard snapshot is unavailable');
          }
        } finally {
          srv.setBoardSnapshot('fresh');
          await page.goto(srv.baseUrl + '/system' + q, { waitUntil: 'load' });
          await waitForPageReady(page);
        }

        srv.setStopAvailable(false);
        try {
          for (const path of ['/system', '/system/machine']) {
            const unavailable = await openPage(browser, srv.baseUrl, [750, 665], path + q);
            try {
              if (!await unavailable.page.getByRole('button', { name: 'Stop agents' }).isDisabled()
                || await unavailable.page.getByRole('button', { name: 'Resume agents' }).count()) {
                faults.push(`${path} allows an action with unavailable controller state`);
              }
            } finally {
              await unavailable.ctx.close();
            }
          }
        } finally {
          srv.setStopAvailable(true);
        }

        // Click ce-edge node: drawer opens, URL updates to /system/ce-edge, shows independent gateway version without OS comparison or behind count, cert words present.
        await page.locator('[data-node-pick="edge"]').click();
        const edgeDrawer = await page.evaluate(() => ({
          path: location.pathname,
          text: document.querySelector('aside.drw')?.textContent.replace(/\s+/g, ' ') || '',
        }));
        if (edgeDrawer.path !== '/system/ce-edge') faults.push(`edge pick path ${edgeDrawer.path}`);
        if (!edgeDrawer.text.includes('ce-edge 0.1.3') || edgeDrawer.text.includes('5.0.145')) faults.push(`edge drawer text: ${edgeDrawer.text}`);
        if (/behind/.test(edgeDrawer.text)) faults.push(`D2 behind leaked into edge drawer: ${edgeDrawer.text}`);
        if (!/valid for at least 14 more days.*judged 16:12/.test(edgeDrawer.text)) faults.push(`edge cert words: ${edgeDrawer.text}`);

        // Close drawer returns to /system with no drawer open (R5 / a4.10).
        await page.locator('[data-sys-close]').click();
        const closedState = await page.evaluate(() => ({
          path: location.pathname,
          drawers: document.querySelectorAll('aside.drw').length,
        }));
        if (closedState.path !== '/system' || closedState.drawers !== 0) {
          faults.push(`R5 close drawer failed: ${JSON.stringify(closedState)}`);
        }

        // Open os drawer, then trigger a FAILED Refresh: working count MUST be suppressed while other fields stay preserved (R5 / a12.2)!
        await page.locator('[data-node-pick="dev"]').click();
        const apiHitsBefore = srv.hits.filter(h => h.path === '/api/system').length;
        srv.failNextSnapshot();
        await page.locator('[data-sys-refresh]').click();
        await page.waitForFunction(() => (document.querySelector('.utb-status')?.textContent || '').includes('Refresh failed'));
        const afterFailedRefresh = await page.evaluate(() => ({
          apiWorkingText: document.querySelector('a.utb-ctl-main')?.textContent.trim() || '',
          agentTabBadge: document.querySelectorAll('.sub-tabs a.sub-tab[href="/agents"] .cnt').length,
          drawerText: document.querySelector('aside.drw')?.textContent.replace(/\s+/g, ' ') || '',
          bodyText: document.querySelector('[data-om-mount]')?.textContent.replace(/\s+/g, ' ') || '',
        }));
        const apiHitsAfter = srv.hits.filter(h => h.path === '/api/system').length;
        if (apiHitsAfter !== apiHitsBefore + 1) faults.push('Refresh did not issue exactly one /api/system call');
        if (!afterFailedRefresh.apiWorkingText.includes('8 working')) {
          faults.push(`System refresh changed the fresh Workboard count: ${afterFailedRefresh.apiWorkingText}`);
        }
        if (afterFailedRefresh.agentTabBadge !== 1) faults.push('Healthy Workboard must keep the Agents badge after a System-only failure');
        if (!afterFailedRefresh.drawerText.includes('5.0.145') || !afterFailedRefresh.drawerText.includes('24.8 / 62 GiB')) {
          faults.push(`R5 failed refresh lost preserved fields: ${afterFailedRefresh.drawerText}`);
        }
        if (!afterFailedRefresh.bodyText.includes('Needs a look')) {
          faults.push('R5 failed refresh blanked findings panel');
        }
        const unexpectedDiag = diag.all().filter(d =>
          !d.includes('status of 500') && !(d.startsWith('asset: HTTP 500 ') && d.endsWith('/api/system')));
        for (const d of unexpectedDiag) faults.push(`system-behavior: ${d}`);

        // D63: live link latency SSE renders chips, mini graphs, and accessible drawer meter from real readings.
        srv.setLatencyEvents([
          ['latency_snapshot', {
            type: 'snapshot', status: 'ok', reason: '', ts: 1764980000,
            interval_s: 2, warn_ms: 150, max_samples: 150,
            links: {
              'laptop-1': { key: 'laptop-1', label: 'laptop-1', name: 'laptop-1 ↔ dev', state: 'live', current_ms: 18, last_ok_ms: 18, last_ok_at: 1764980000, reason: '', samples: [17, 18, 19, 18] },
              'laptop-2': { key: 'laptop-2', label: 'laptop-2', name: 'laptop-2 ↔ dev', state: 'offline', current_ms: null, last_ok_ms: null, last_ok_at: null, reason: 'timeout', samples: [null, null, null] },
              fold: { key: 'fold', label: 'phone', name: 'phone ↔ dev', state: 'warning', current_ms: 172, last_ok_ms: 172, last_ok_at: 1764980000, reason: '', samples: [12, 172] },
              edge: { key: 'edge', label: 'ce-edge', name: 'dev ↔ ce-edge', state: 'live', current_ms: 4, last_ok_ms: 4, last_ok_at: 1764980000, reason: '', samples: [4, 4] },
            },
          }],
          ['latency', {
            type: 'tick', status: 'ok', ts: 1764980002,
            links: {
              'laptop-1': { s: 'live', m: 19, ok: 19, at: 1764980002 },
              'laptop-2': { s: 'offline', m: null, ok: null, at: null, r: 'backoff' },
              fold: { s: 'warning', m: 176, ok: 176, at: 1764980002 },
              edge: { s: 'live', m: 5, ok: 5, at: 1764980002 },
            },
          }],
        ]);
        const latPage = await ctx.newPage();
        await latPage.goto(srv.baseUrl + '/system' + q, { waitUntil: 'load' });
        await latPage.waitForSelector('.lat-chip[data-lat-link="laptop-1"]', { timeout: 3000 });
        await latPage.click('[data-node-pick="fold"]');
        await latPage.waitForSelector('aside.drw[data-node="fold"] section.lat[data-lat-link="fold"]', { timeout: 3000 });
        const d63Check = await latPage.evaluate(() => ({
          chips: document.querySelectorAll('.lat-chip[data-lat-link]').length,
          miniSvgs: document.querySelectorAll('.lat-chip .lat-mini svg').length,
          meterAria: document.querySelector('aside.drw section.lat .lat-plot')?.getAttribute('aria-label') || '',
          meterState: document.querySelector('aside.drw section.lat')?.dataset.state || '',
          laptopTwoState: document.querySelector('.lat-chip[data-lat-link="laptop-2"]')?.dataset.state || '',
          laptopOneText: document.querySelector('.lat-chip[data-lat-link="laptop-1"]')?.textContent.trim() || '',
        }));
        if (d63Check.chips !== 4 || d63Check.miniSvgs !== 4) {
          faults.push(`D63 expected 4 link chips + 4 mini graphs, got ${JSON.stringify(d63Check)}`);
        }
        if (d63Check.meterState !== 'warning' || !d63Check.meterAria.includes('176 ms') || d63Check.laptopTwoState !== 'offline' || !d63Check.laptopOneText.includes('19')) {
          faults.push(`D63 drawer meter / link state mismatch: ${JSON.stringify(d63Check)}`);
        }
        await ctx.close();
        checks.systemCore = 'ok';
      } finally {
        await srv.close();
      }
    }

    // C. R6: Held first read shows loading shell before /api/system resolves, and failed first read shows clear error + active Refresh
    {
      const srv = await startServer({ env: trusted, variant: 'default' });
      try {
        const hold = srv.holdNextSnapshot();
        const ctx = await createGuardedContext(browser, srv.baseUrl, { viewport: { width: 1440, height: 900 }, colorScheme: 'dark' });
        await ctx.addInitScript(frozenClockScript(FIXTURE_CLOCK));
        const page = await ctx.newPage();
        const diag = attachPageDiagnostics(page);
        const navPromise = page.goto(srv.baseUrl + '/system/forge' + q, { waitUntil: 'load' });
        await hold.requested;
        await page.locator('[data-sys-loading]').waitFor({ state: 'visible' });
        const shellWhileHeld = await page.evaluate(() => ({
          loadingVisible: Boolean(document.querySelector('[data-sys-loading]')),
          refreshBtnCount: document.querySelectorAll('[data-sys-refresh]').length,
          readyAttr: document.documentElement.dataset.ready || '',
        }));
        if (!shellWhileHeld.loadingVisible || shellWhileHeld.refreshBtnCount !== 1) {
          faults.push(`R6 held first read missing shell: ${JSON.stringify(shellWhileHeld)}`);
        }
        hold.release();
        await navPromise;
        await waitForPageReady(page);
        if ((await page.locator('.topo-svg').count()) !== 1) faults.push('R6 topology did not draw after held read resolved');

        // Failed first read on /system/machine shows explicit error + active Refresh, never blank.
        srv.failNextSnapshot();
        await page.goto(srv.baseUrl + '/system/machine' + q, { waitUntil: 'load' });
        await waitForPageReady(page);
        const failedFirst = await page.evaluate(() => ({
          hasError: Boolean(document.querySelector('[data-sys-error]')),
          refreshDisabled: Boolean(document.querySelector('[data-sys-refresh]')?.disabled),
          status: document.querySelector('.utb-status')?.textContent.trim() || '',
        }));
        if (!failedFirst.hasError || failedFirst.refreshDisabled || !failedFirst.status.includes('request failed')) {
          faults.push(`R6 failed first read wrong state: ${JSON.stringify(failedFirst)}`);
        }
        const unexpectedDiag = diag.all().filter(d =>
          !d.includes('status of 500') && d !== `asset: HTTP 500 ${srv.baseUrl}/api/system?view=machine`);
        for (const d of unexpectedDiag) faults.push(`held-or-failed: ${d}`);
        await ctx.close();
        checks.heldAndFailedFirstRead = 'ok';
      } finally {
        await srv.close();
      }
    }

    // D. R4 distinct finding states + CHECKOUT_OLDER INFO never waiting + R3 /home states & missing pressure + RAM overlap
    {
      const srv = await startServer({ env: trusted, variant: 'findings-missing' });
      try {
        const ctx = await createGuardedContext(browser, srv.baseUrl, { viewport: { width: 1440, height: 900 }, colorScheme: 'dark' });
        await ctx.addInitScript(frozenClockScript(FIXTURE_CLOCK));
        const page = await ctx.newPage();
        const diag = attachPageDiagnostics(page);

        const stateChecks = [
          ['findings-missing', 'not-collected', 'missing', 'could not be read'],
          ['findings-stale', 'not-collected', 'stale', 'stale'],
          ['findings-malformed', 'not-collected', 'malformed', 'malformed'],
          ['findings-oversized', 'partial', 'oversized', '16 KiB'],
          ['findings-partial', 'partial', 'partial', 'partial'],
          ['findings-empty', 'not-collected', 'empty', 'no check results'],
          ['findings-clear', 'clear', 'clear', 'Nothing needs a look'],
        ];
        for (const [variant, wantNeeds, wantState, wantText] of stateChecks) {
          srv.setPayload(buildSystemPayload({ variant }));
          await page.goto(srv.baseUrl + '/system/forge' + q, { waitUntil: 'load' });
          await waitForPageReady(page);
          const got = await page.evaluate(() => {
            const el = document.querySelector('[data-sys-needs]');
            return {
              needs: el?.dataset.needsLook || '',
              state: el?.dataset.findingsState || '',
              text: el?.textContent.replace(/\s+/g, ' ') || '',
            };
          });
          if (got.needs !== wantNeeds || got.state !== wantState || !got.text.includes(wantText)) {
            faults.push(`R4 ${variant}: got ${JSON.stringify(got)}, expected ${wantNeeds}/${wantState}/${wantText}`);
          }
          if (variant !== 'findings-clear' && got.text.includes('Nothing needs a look')) {
            faults.push(`R4 ${variant} falsely displayed "Nothing needs a look"`);
          }
        }

        // CHECKOUT_OLDER INFO must never show waiting hint/command; UNKNOWN must be preserved.
        srv.setPayload(buildSystemPayload({ variant: 'findings-checkout-older' }));
        await page.goto(srv.baseUrl + '/system/forge' + q, { waitUntil: 'load' });
        await waitForPageReady(page);
        const olderCheck = await page.evaluate(() => {
          const rel = document.querySelector('[data-finding="dev/release"]');
          const unk = document.querySelector('[data-finding="secrets/status"]');
          return {
            relText: rel?.textContent.replace(/\s+/g, ' ') || '',
            relCmds: rel ? rel.querySelectorAll('.part-cmd-box').length : -1,
            unkLevel: unk?.querySelector('[data-level]')?.dataset.level || '',
          };
        });
        if (!olderCheck.relText.includes('CHECKOUT_OLDER') || olderCheck.relText.includes('waiting') || olderCheck.relCmds !== 0) {
          faults.push(`R4 CHECKOUT_OLDER wrong rendering: ${JSON.stringify(olderCheck)}`);
        }
        if (olderCheck.unkLevel !== 'UNKNOWN') faults.push(`R4 UNKNOWN not preserved: ${JSON.stringify(olderCheck)}`);

        // R3 /home part_of_root, not_collected, missing pressure file, and RAM overlap
        srv.setPayload(buildSystemPayload({ variant: 'home-part-of-root' }));
        await page.goto(srv.baseUrl + '/system/machine' + q, { waitUntil: 'load' });
        await waitForPageReady(page);
        const partText = await page.locator('[data-disk-mount="/home"]').textContent();
        if (!partText.includes('/home is part of /')) faults.push(`R3 part_of_root wrong: ${partText}`);

        srv.setPayload(buildSystemPayload({ variant: 'degraded' }));
        srv.setBoardSnapshot('stale');
        await page.goto(srv.baseUrl + '/system/machine' + q, { waitUntil: 'load' });
        await waitForPageReady(page);
        const degText = await page.evaluate(() => ({
          home: document.querySelector('[data-disk-mount="/home"]')?.textContent || '',
          memPsi: document.querySelector('[data-psi="mem"]')?.textContent || '',
          working: document.querySelector('a.utb-ctl-main')?.textContent || '',
        }));
        if (!degText.home.includes('/home: not collected')) faults.push(`R3 not_collected wrong: ${degText.home}`);
        if (!degText.memPsi.includes('not checked')) faults.push(`R3 missing pressure wrong: ${degText.memPsi}`);
        if (!degText.working.includes('not read')) faults.push(`R5 stale working wrong: ${degText.working}`);
        srv.setBoardSnapshot('fresh');

        srv.setPayload(buildSystemPayload({ variant: 'ram-overlap' }));
        await page.goto(srv.baseUrl + '/system/machine' + q, { waitUntil: 'load' });
        await waitForPageReady(page);
        const ramOverlap = await page.evaluate(() => ({
          legend: document.querySelector('[data-ram-panel] .fchart-legend')?.textContent.replace(/\s+/g, ' ') || '',
          appsW: document.querySelector('[data-ram-panel] .gauge-fill:not(.cache)')?.style.width || '',
          cacheW: document.querySelector('[data-ram-panel] .gauge-fill.cache')?.style.width || '',
        }));
        if (!ramOverlap.legend.includes('cache 28 GiB') || !ramOverlap.legend.includes('free 10 GiB')
            || ramOverlap.appsW !== '53.1%' || ramOverlap.cacheW !== '31.3%') {
          faults.push(`RAM overlap calculation mismatch: ${JSON.stringify(ramOverlap)}`);
        }

        // Hostile escaping: < & " rendered as text once, zero script execution.
        srv.setPayload(buildSystemPayload({ variant: 'hostile' }));
        await page.goto(srv.baseUrl + '/system/forge' + q, { waitUntil: 'load' });
        await waitForPageReady(page);
        const escCheck = await page.evaluate(() => ({
          pwn: window.__pwn,
          injectedImgs: document.querySelectorAll('img[src="x"]').length,
          title: document.querySelector('[data-finding="relay/token"] .wait-card-title')?.textContent || '',
        }));
        if (escCheck.pwn !== undefined || escCheck.injectedImgs !== 0
            || escCheck.title !== 'token · <img src=x onerror="window.__pwn=1">&"quote"') {
          faults.push(`Escaping check failed: ${JSON.stringify(escCheck)}`);
        }

        // #856 slice 1: disk forecast, Where the space goes (partial + escaping + pending/stale),
        // and sustained vs pending memory-pressure warnings.
        const slice856 = buildSystemPayload({ variant: 'default' });
        const GiB = 1024 ** 3;
        slice856.pressure.memory = { checked: true, some_avg60: 14.5, full_avg60: 1.4 };
        slice856.monitor_findings.items.push({
          key: 'dev/pressure:memory', level: 'WARN',
          detail: 'some avg60=14.50%, full avg60=1.40%; check: systemd-cgtop -m -b -n1',
          words: 'memory pressure · some avg60=14.50%, full avg60=1.40%',
          judged_at: slice856.monitor_findings.sweep_at,
          phase: 'open', sustained: true, bad_sweeps: 2,
          hint: 'should be stripped', command: 'systemd-cgtop -m -b -n1',
        });
        slice856.monitor_findings.items.push({
          key: 'dev/disk-forecast:/home', level: 'WARN',
          detail: 'full in about 3 days (14.00 GiB/day, 43.00 GiB free)',
          words: 'disk forecast on /home · full in about 3 days (14.00 GiB/day, 43.00 GiB free)',
          judged_at: slice856.monitor_findings.sweep_at,
        });
        slice856.storage = {
          available: true, status: 'complete', reason: '', sweep_at: slice856.monitor_findings.sweep_at,
          disk_forecast: {
            '/': { status: 'steady', samples: 24, span_s: 7200, growth_bytes_per_day: 0, days_to_full: null },
            '/home': { status: 'warn', samples: 24, span_s: 7200, growth_bytes_per_day: 14 * GiB, days_to_full: 3.1 },
            '/boot': { status: 'insufficient_history', samples: 1, span_s: 0, growth_bytes_per_day: null, days_to_full: null },
          },
          space_scan: {
            available: true, status: 'partial', reason: 'time_cap', reasons: ['time_cap', 'unreadable_entries'], partial: true,
            mount: '/home', scope: '/home (owner-readable)', part_of_root: false, root: '~', day: '2026-12-03',
            scanned_at: slice856.monitor_findings.sweep_at - 3600, skipped_podman: true, unreadable_entries: 2,
            total_bytes: 210 * GiB, other_folders_bytes: 12 * GiB, other_folders_count: 3,
            folders: [
              {
                label: '~/evidence', path: '~/evidence', bytes: 96 * GiB, collapsed: false, other_bytes: 6 * GiB,
                children: [
                  { label: 'os', path: '~/evidence/fixture/os', bytes: 60 * GiB, children: [{ label: 'runs', path: '~/evidence/fixture/os/runs', bytes: 40 * GiB }] },
                  { label: 'pod', path: '~/evidence/pod', bytes: 30 * GiB, children: [] },
                ],
              },
              { label: 'Orca and agent caches', path: 'Orca and agent caches', bytes: 54 * GiB, collapsed: true, other_bytes: 0, children: [] },
              { label: '~/dev', path: '~/dev', bytes: 24 * GiB, collapsed: false, other_bytes: 0, children: [] },
              { label: '~/worktrees', path: '~/worktrees', bytes: 16 * GiB, collapsed: false, other_bytes: 0, children: [] },
              { label: '~/.ssh', path: '~/.ssh', bytes: 8 * GiB, collapsed: false, other_bytes: 0, children: [] },
            ],
            files: [
              { path: '~/evidence/<img src=x onerror="window.__pwn=1">.webm', bytes: 11 * GiB },
              { path: '~/evidence/file2.zip', bytes: 8 * GiB },
              { path: '~/evidence/file3.zip', bytes: 6 * GiB },
              { path: '~/evidence/file4.zip', bytes: 5 * GiB },
              { path: '~/evidence/file5.zip', bytes: 4 * GiB },
              { path: '~/evidence/file6.zip', bytes: 3 * GiB },
            ],
            mounts: {
              '/home': {
                available: true, status: 'partial', reason: 'time_cap', reasons: ['time_cap', 'unreadable_entries'], partial: true,
                mount: '/home', scope: '/home (owner-readable)', skipped_podman: true, unreadable_entries: 2,
                total_bytes: 210 * GiB, other_folders_bytes: 12 * GiB, other_folders_count: 3,
                folders: [
                  {
                    label: '~/evidence', path: '~/evidence', bytes: 96 * GiB, collapsed: false, other_bytes: 6 * GiB,
                    children: [
                      { label: 'os', path: '~/evidence/fixture/os', bytes: 60 * GiB, children: [{ label: 'runs', path: '~/evidence/fixture/os/runs', bytes: 40 * GiB }] },
                      { label: 'pod', path: '~/evidence/pod', bytes: 30 * GiB, children: [] },
                    ],
                  },
                  { label: 'Orca and agent caches', path: 'Orca and agent caches', bytes: 54 * GiB, collapsed: true, other_bytes: 0, children: [] },
                  { label: '~/dev', path: '~/dev', bytes: 24 * GiB, collapsed: false, other_bytes: 0, children: [] },
                  { label: '~/worktrees', path: '~/worktrees', bytes: 16 * GiB, collapsed: false, other_bytes: 0, children: [] },
                  { label: '~/.ssh', path: '~/.ssh', bytes: 8 * GiB, collapsed: false, other_bytes: 0, children: [] },
                ],
                files: [
                  { path: '~/evidence/<img src=x onerror="window.__pwn=1">.webm', bytes: 11 * GiB },
                  { path: '~/evidence/file2.zip', bytes: 8 * GiB },
                  { path: '~/evidence/file3.zip', bytes: 6 * GiB },
                  { path: '~/evidence/file4.zip', bytes: 5 * GiB },
                  { path: '~/evidence/file5.zip', bytes: 4 * GiB },
                  { path: '~/evidence/file6.zip', bytes: 3 * GiB },
                ],
              },
              '/': {
                available: true, status: 'complete', partial: false, mount: '/', scope: '/ (owner-readable)',
                skipped_virtual: true, total_bytes: 36 * GiB, other_folders_bytes: 0, other_folders_count: 0,
                folders: [{ label: '/usr', path: '/usr', bytes: 24 * GiB, collapsed: false, other_bytes: 0, children: [] }],
                files: [{ path: '/var/log/journal.bin', bytes: 2 * GiB }],
              },
              '/boot': {
                available: true, status: 'complete', partial: false, mount: '/boot', scope: '/boot (owner-readable)',
                total_bytes: 50 * 1024 * 1024, other_folders_bytes: 0, other_folders_count: 0,
                folders: [{ label: '/boot/efi', path: '/boot/efi', bytes: 50 * 1024 * 1024, collapsed: false, other_bytes: 0, children: [] }],
                files: [{ path: '/boot/vmlinuz-linux', bytes: 14 * 1024 * 1024 }],
              },
            },
          },
        };
        srv.setPayload(slice856);
        await page.goto(srv.baseUrl + '/system/machine' + q, { waitUntil: 'load' });
        await waitForPageReady(page);
        const s856Check = await page.evaluate(() => ({
          pwn: window.__pwn,
          injectedImgs: document.querySelectorAll('img[src="x"]').length,
          memCard: document.querySelector('[data-psi="mem"]')?.textContent.replace(/\s+/g, ' ') || '',
          memThCount: document.querySelectorAll('[data-psi="mem"] .psi-th').length,
          memFindingCmds: document.querySelectorAll('[data-finding="dev/pressure:memory"] .part-cmd-box').length,
          hasMemFinding: Boolean(document.querySelector('[data-finding="dev/pressure:memory"]')),
          hasFcFinding: Boolean(document.querySelector('[data-finding="dev/disk-forecast:/home"]')),
          homeFc: document.querySelector('[data-disk-mount="/home"] [data-disk-forecast]')?.textContent || '',
          rootFc: document.querySelector('[data-disk-mount="/"] [data-disk-forecast]')?.textContent || '',
          bootFc: document.querySelector('[data-disk-mount="/boot"] [data-disk-forecast]')?.textContent || '',
          spaceState: document.querySelector('[data-space-scan]')?.dataset.spaceState || '',
          spaceText: document.querySelector('[data-space-scan]')?.textContent.replace(/\s+/g, ' ') || '',
          tmapButtons: document.querySelectorAll('[data-tmap-root] button.tmap-blk[data-tmap-zoom]').length,
          hasOtherBlock: Boolean(document.querySelector('[data-tmap-zoom="__other__"]')),
          mountRadios: document.querySelectorAll('[data-space-mount]').length,
          spaceNote: document.querySelector('[data-space-scan] .kit-note')?.textContent || '',
          mountChecks: [...document.querySelectorAll('[data-space-mount]')].map(b => [
            b.dataset.spaceMount, b.getAttribute('aria-checked'),
            b.querySelector(':scope > .ck')?.textContent || '',
            b.querySelector(':scope > .ck') ? getComputedStyle(b.querySelector(':scope > .ck')).visibility : '',
          ]),
          fileRows: document.querySelectorAll('[data-biggest-files] tbody tr').length,
          firstFile: document.querySelector('[data-biggest-files] tbody th')?.textContent || '',
        }));
        if (s856Check.pwn !== undefined || s856Check.injectedImgs !== 0
            || !s856Check.hasMemFinding || !s856Check.hasFcFinding || s856Check.memFindingCmds !== 0
            || s856Check.memThCount !== 1 || !s856Check.memCard.includes('under pressure · 2 sweeps')
            || !s856Check.homeFc.includes('! full in about 3 days')
            || !s856Check.rootFc.includes('steady')
            || !s856Check.bootFc.includes('forecast needs 1 h of sweeps')
            || s856Check.spaceState !== 'partial' || !s856Check.spaceText.includes('partial scan')
            || s856Check.tmapButtons !== 5 || !s856Check.hasOtherBlock || s856Check.mountRadios !== 3
            || s856Check.spaceNote.includes('Blocks are sized by allocated space')
            || s856Check.spaceNote.includes('Tap one to look inside')
            || JSON.stringify(s856Check.mountChecks) !== JSON.stringify([['/home', 'true', '✓', 'visible'], ['/', 'false', '✓', 'hidden'], ['/boot', 'false', '✓', 'hidden']])
            || s856Check.fileRows !== 5
            || s856Check.firstFile !== '~/evidence/<img src=x onerror="window.__pwn=1">.webm') {
          faults.push(`#856 slice 1 Machine check failed: ${JSON.stringify(s856Check)}`);
        }
        // Finding 10: Accessible two-level drill-down into ~/evidence, Back, and drill into Other folders + Escape.
        await page.locator('[data-tmap-zoom="~/evidence"]').click();
        const drillCheck = await page.evaluate(() => ({
          level: document.querySelector('[data-tmap-root]')?.dataset.tmapLevel || '',
          text: document.querySelector('[data-space-scan]')?.textContent.replace(/\s+/g, ' ') || '',
          hasBack: Boolean(document.querySelector('[data-tmap-back]')),
        }));
        if (drillCheck.level !== '2' || !drillCheck.hasBack || !drillCheck.text.includes('os')
            || !drillCheck.text.includes('Other in ~/evidence')) {
          faults.push(`#856 treemap drill-down failed: ${JSON.stringify(drillCheck)}`);
        }
        await page.locator('[data-tmap-back]').click();
        await page.locator('[data-tmap-zoom="__other__"]').click();
        const otherCheck = await page.evaluate(() => ({
          level: document.querySelector('[data-tmap-root]')?.dataset.tmapLevel || '',
          text: document.querySelector('[data-space-scan]')?.textContent.replace(/\s+/g, ' ') || '',
        }));
        if (otherCheck.level !== '2' || !otherCheck.text.includes('~/.ssh') || !otherCheck.text.includes('Additional smaller folders')) {
          faults.push(`#856 treemap Other folders drill-down failed: ${JSON.stringify(otherCheck)}`);
        }
        await page.keyboard.press('Escape');
        const backLevel = await page.locator('[data-tmap-root]').getAttribute('data-tmap-level');
        if (backLevel !== '1') faults.push(`#856 treemap Escape did not return to level 1: ${backLevel}`);

        // Finding 4: Multi-mount selector switches to / and updates treemap + biggest files.
        await page.locator('[data-space-mount="/"]').click();
        const rootMountCheck = await page.evaluate(() => ({
          active: document.querySelector('[data-space-scan]')?.dataset.spaceActiveMount || '',
          spaceText: document.querySelector('[data-space-scan]')?.textContent.replace(/\s+/g, ' ') || '',
          firstFile: document.querySelector('[data-biggest-files] tbody th')?.textContent || '',
        }));
        if (rootMountCheck.active !== '/' || !rootMountCheck.spaceText.includes('/usr') || rootMountCheck.firstFile !== '/var/log/journal.bin') {
          faults.push(`#856 mount selector switch failed: ${JSON.stringify(rootMountCheck)}`);
        }
        await page.locator('[data-space-mount="/home"]').click();
        await page.locator('[data-space-files-toggle]').click();
        const expandedRows = await page.locator('[data-biggest-files] tbody tr').count();
        if (expandedRows !== 6) faults.push(`#856 biggest files toggle expected 6 rows, got ${expandedRows}`);

        // Finding 9: Recovering sustained memory pressure shows recovering 1/4 good + retained cause.
        const recPressure = buildSystemPayload({ variant: 'findings-clear' });
        recPressure.pressure.memory = { checked: true, some_avg60: 1.0, full_avg60: 0.0 };
        recPressure.monitor_findings.items.push({
          key: 'dev/pressure:memory', level: 'WARN',
          detail: 'some avg60=14.50%, full avg60=1.40% (recovering 1/4; current: some avg60=1.00%, full avg60=0.00%)',
          words: 'memory pressure · some avg60=14.50%, full avg60=1.40% (recovering 1/4; current: some avg60=1.00%, full avg60=0.00%)',
          judged_at: recPressure.monitor_findings.sweep_at,
          phase: 'open', sustained: true, sample_state: 'recovering',
          bad_sweeps: 2, good_sweeps: 1, recover_sweeps: 4,
          cause_detail: 'some avg60=14.50%, full avg60=1.40%',
          current_detail: 'some avg60=1.00%, full avg60=0.00%',
        });
        srv.setPayload(recPressure);
        await page.goto(srv.baseUrl + '/system/machine' + q, { waitUntil: 'load' });
        await waitForPageReady(page);
        const recCheck = await page.evaluate(() => ({
          memCard: document.querySelector('[data-psi="mem"]')?.textContent.replace(/\s+/g, ' ') || '',
          findingText: document.querySelector('[data-finding="dev/pressure:memory"]')?.textContent.replace(/\s+/g, ' ') || '',
        }));
        if (!recCheck.memCard.includes('recovering · 1/4 good') || !recCheck.findingText.includes('14.50%') || !recCheck.findingText.includes('recovering 1/4')) {
          faults.push(`#856 recovering pressure check failed: ${JSON.stringify(recCheck)}`);
        }

        // Pending (1-sweep, sustained=false) pressure must NOT appear in Needs a look.
        const pendingPressure = buildSystemPayload({ variant: 'findings-clear' });
        pendingPressure.monitor_findings.items.push({
          key: 'dev/pressure:memory', level: 'WARN', detail: 'some avg60=12.00%, full avg60=0.10%',
          words: 'memory pressure · some avg60=12.00%, full avg60=0.10%',
          judged_at: pendingPressure.monitor_findings.sweep_at,
          phase: 'pending', sustained: false, bad_sweeps: 1,
        });
        pendingPressure.storage = {
          available: true, status: 'complete', reason: '', sweep_at: pendingPressure.monitor_findings.sweep_at,
          disk_forecast: { '/': { status: 'steady' }, '/home': { status: 'steady' }, '/boot': { status: 'steady' } },
          space_scan: { available: false, status: 'pending', reason: 'awaiting_nightly_window', next_window: '03:00-06:00 China time', folders: [], files: [] },
        };
        srv.setPayload(pendingPressure);
        await page.goto(srv.baseUrl + '/system/machine' + q, { waitUntil: 'load' });
        await waitForPageReady(page);
        const pendCheck = await page.evaluate(() => ({
          hasMemFinding: Boolean(document.querySelector('[data-finding="dev/pressure:memory"]')),
          memCard: document.querySelector('[data-psi="mem"]')?.textContent.replace(/\s+/g, ' ') || '',
          spaceState: document.querySelector('[data-space-scan]')?.dataset.spaceState || '',
        }));
        if (pendCheck.hasMemFinding || !pendCheck.memCard.includes('1 sweep · needs 2') || pendCheck.spaceState !== 'pending') {
          faults.push(`#856 pending pressure/scan check failed: ${JSON.stringify(pendCheck)}`);
        }

        // #856 slice 2: Memory by service (cgroup) and Memory by tool (summed RSS), both on om-monitor 5-min cadence.
        const memSlice = buildSystemPayload({ variant: 'findings-clear' });
        memSlice.storage = {
          available: true, status: 'complete', reason: '', sweep_at: memSlice.monitor_findings.sweep_at,
          disk_forecast: { '/': { status: 'steady' }, '/home': { status: 'steady' }, '/boot': { status: 'steady' } },
          space_scan: { available: false, status: 'pending', reason: 'awaiting_nightly_window', next_window: '03:00-06:00 China time', folders: [], files: [] },
          memory_services: {
            available: true, status: 'complete', reason: '', reasons: [], partial: false,
            cadence_s: 300, sampled_at: memSlice.monitor_findings.sweep_at, metric: 'cgroup_memory_current',
            total_groups: 10, other_bytes: 256 * 1024 ** 2, other_count: 1,
            items: [
              { name: 'orca-serve.service', bytes: 12 * 1024 ** 3 },
              { name: 'om-browser.service', bytes: 4 * 1024 ** 3 },
              { name: 'om-monitor.service', bytes: 2 * 1024 ** 3 },
              { name: 'svc<escape>&".service', bytes: 1 * 1024 ** 3 },
              { name: 'machine.slice', bytes: 900 * 1024 ** 2 },
              { name: 'om-hermes.service', bytes: 600 * 1024 ** 2 },
              { name: 'user.slice', bytes: 400 * 1024 ** 2 },
              { name: 'tailscaled.service', bytes: 200 * 1024 ** 2 },
              { name: 'sshd.service', bytes: 100 * 1024 ** 2 },
            ],
          },
          memory_tools: {
            available: true, status: 'partial', reason: 'proc_cap', reasons: ['proc_cap'], partial: true,
            metric: 'summed_rss', cadence_s: 300, sampled_at: memSlice.monitor_findings.sweep_at,
            total_groups: 3, other_bytes: 0, other_count: 0, other_procs: 0,
            items: [
              { name: 'chromium', bytes: 8 * 1024 ** 3, procs: 24 },
              { name: 'node', bytes: 3 * 1024 ** 3, procs: 8 },
              { name: 'tool<b>', bytes: 512 * 1024 ** 2, procs: 1 },
            ],
          },
        };
        srv.setPayload(memSlice);
        await page.goto(srv.baseUrl + '/system/machine' + q, { waitUntil: 'load' });
        await waitForPageReady(page);
        const srvMemCheck = await page.evaluate(() => ({
          hasPair: Boolean(document.querySelector('[data-check-pair="machram"]')),
          title: document.querySelector('[data-mem-box] .hd-l')?.textContent.trim() || '',
          rows: document.querySelectorAll('[data-mem-box] [data-mem-row]').length,
          cadence: document.querySelector('[data-mem-cadence]')?.textContent || '',
          moreText: document.querySelector('[data-mem-more]')?.textContent.trim() || '',
          escapedPresent: document.querySelector('[data-mem-box]')?.textContent.includes('svc<escape>&".service') || false,
          noInjectedTag: !document.querySelector('[data-mem-box] escape'),
          memChecks: [...document.querySelectorAll('[data-mem-tab-btn]')].map(b => [
            b.dataset.memTabBtn, b.getAttribute('aria-checked'),
            b.querySelector(':scope > .ck')?.textContent || '',
            b.querySelector(':scope > .ck') ? getComputedStyle(b.querySelector(':scope > .ck')).visibility : '',
          ]),
          scrollOverflow: document.documentElement.scrollWidth > document.documentElement.clientWidth,
        }));
        if (!srvMemCheck.hasPair || srvMemCheck.title !== 'Memory by service' || srvMemCheck.rows !== 8
            || !srvMemCheck.cadence.includes('every 5 min') || srvMemCheck.cadence.includes('live · 5 s')
            || srvMemCheck.moreText !== 'Show 1 more' || !srvMemCheck.escapedPresent || !srvMemCheck.noInjectedTag
            || JSON.stringify(srvMemCheck.memChecks) !== JSON.stringify([['services', 'true', '✓', 'visible'], ['tools', 'false', '✓', 'hidden']])
            || srvMemCheck.scrollOverflow) {
          faults.push(`#856 memory-by-service check failed: ${JSON.stringify(srvMemCheck)}`);
        }

        // Expand Services list ("Show 1 more" -> 9 items + Other row).
        await page.locator('[data-mem-more]').click();
        const memExpandedRows = await page.locator('[data-mem-box] [data-mem-row]').count();
        if (memExpandedRows !== 10) {
          faults.push(`#856 memory-by-service expand expected 10 rows (9 + Other), got ${memExpandedRows}`);
        }

        // Switch to Tools tab via segmented control; verify honest summed RSS label, partial reason, and escaping.
        await page.locator('[data-mem-tab-btn="tools"]').click();
        const toolsCheck = await page.evaluate(() => ({
          title: document.querySelector('[data-mem-box] .hd-l')?.textContent.trim() || '',
          tab: document.querySelector('[data-mem-box]')?.dataset.memTab || '',
          state: document.querySelector('[data-mem-box]')?.dataset.memState || '',
          rows: document.querySelectorAll('[data-mem-box] [data-mem-row]').length,
          cadence: document.querySelector('[data-mem-cadence]')?.textContent || '',
          text: document.querySelector('[data-mem-box]')?.textContent.replace(/\s+/g, ' ') || '',
          noInjectedB: !document.querySelector('[data-mem-box] .mn b'),
          memChecks: [...document.querySelectorAll('[data-mem-tab-btn]')].map(b => [
            b.dataset.memTabBtn, b.getAttribute('aria-checked'),
            b.querySelector(':scope > .ck')?.textContent || '',
            b.querySelector(':scope > .ck') ? getComputedStyle(b.querySelector(':scope > .ck')).visibility : '',
          ]),
        }));
        if (toolsCheck.title !== 'Memory by tool' || toolsCheck.tab !== 'tools' || toolsCheck.state !== 'partial'
            || JSON.stringify(toolsCheck.memChecks) !== JSON.stringify([['services', 'false', '✓', 'hidden'], ['tools', 'true', '✓', 'visible']])
            || toolsCheck.rows !== 3 || !toolsCheck.cadence.includes('every 5 min')
            || !toolsCheck.cadence.includes('summed RSS') || !toolsCheck.cadence.includes('process cap reached')
            || !toolsCheck.text.includes('chromium (24)') || !toolsCheck.text.includes('tool<b>') || !toolsCheck.noInjectedB) {
          faults.push(`#856 memory-by-tool check failed: ${JSON.stringify(toolsCheck)}`);
        }

        // Overflow-only Other (other_count === 0, other_bytes > 0, other_procs > 0, other_overflow === true)
        // must still render an Other row without pretending an exact group count.
        const ovMem = buildSystemPayload({ variant: 'findings-clear' });
        ovMem.storage = {
          available: true, status: 'complete', reason: '', sweep_at: ovMem.monitor_findings.sweep_at,
          disk_forecast: { '/': { status: 'steady' }, '/home': { status: 'steady' }, '/boot': { status: 'steady' } },
          space_scan: { available: false, status: 'pending', reason: 'awaiting_nightly_window', next_window: '03:00-06:00 China time', folders: [], files: [] },
          memory_services: {
            available: true, status: 'complete', reason: '', reasons: [], partial: false,
            cadence_s: 300, sampled_at: ovMem.monitor_findings.sweep_at, metric: 'cgroup_memory_current',
            total_groups: 1, other_bytes: 0, other_count: 0,
            items: [{ name: 'orca-serve.service', bytes: 4 * 1024 ** 3 }],
          },
          memory_tools: {
            available: true, status: 'partial', reason: 'group_cap', reasons: ['group_cap'], partial: true,
            metric: 'summed_rss', cadence_s: 300, sampled_at: ovMem.monitor_findings.sweep_at,
            total_groups: 2, other_bytes: 512 * 1024 ** 2, other_count: 0, other_procs: 3, other_overflow: true,
            items: [
              { name: 'chromium', bytes: 8 * 1024 ** 3, procs: 24 },
              { name: 'node', bytes: 3 * 1024 ** 3, procs: 8 },
            ],
          },
        };
        srv.setPayload(ovMem);
        await page.goto(srv.baseUrl + '/system/machine' + q, { waitUntil: 'load' });
        await waitForPageReady(page);
        await page.locator('[data-mem-tab-btn="tools"]').click();
        const ovCheck = await page.evaluate(() => ({
          rows: document.querySelectorAll('[data-mem-box] [data-mem-row]').length,
          labels: [...document.querySelectorAll('[data-mem-box] [data-mem-row] .mn')].map(el => el.textContent.trim()),
          cadence: document.querySelector('[data-mem-cadence]')?.textContent || '',
        }));
        if (ovCheck.rows !== 3 || !ovCheck.labels.includes('Other (3 procs)')
            || ovCheck.labels.includes('Other (0)') || !ovCheck.cadence.includes('group cap reached')) {
          faults.push(`#856 overflow-only Other check failed: ${JSON.stringify(ovCheck)}`);
        }

        // Tracked remainder + overflow indicates unknown extra groups with '+' rather than pretending exact.
        ovMem.storage.memory_tools.other_count = 2;
        srv.setPayload(ovMem);
        await page.goto(srv.baseUrl + '/system/machine' + q, { waitUntil: 'load' });
        await waitForPageReady(page);
        await page.locator('[data-mem-tab-btn="tools"]').click();
        const ovPlusLabels = await page.evaluate(() =>
          [...document.querySelectorAll('[data-mem-box] [data-mem-row] .mn')].map(el => el.textContent.trim()));
        if (!ovPlusLabels.includes('Other (2+)') || ovPlusLabels.includes('Other (2)')) {
          faults.push(`#856 overflow-plus Other label check failed: ${JSON.stringify(ovPlusLabels)}`);
        }

        // Stale storage renders explicit stale state for both Services and Tools.
        const staleMem = buildSystemPayload({ variant: 'findings-clear' });
        staleMem.storage = {
          available: false, status: 'stale', reason: 'stale', sweep_at: null,
          disk_forecast: { '/': { status: 'unavailable' }, '/home': { status: 'unavailable' }, '/boot': { status: 'unavailable' } },
          space_scan: { available: false, status: 'stale', reason: 'stale', folders: [], files: [] },
          memory_services: { available: false, status: 'stale', reason: 'stale', items: [] },
          memory_tools: { available: false, status: 'stale', reason: 'stale', items: [] },
        };
        srv.setPayload(staleMem);
        await page.goto(srv.baseUrl + '/system/machine' + q, { waitUntil: 'load' });
        await waitForPageReady(page);
        const srvStale = await page.locator('[data-mem-box]').textContent();
        if (!srvStale.includes('Memory by service · stale')) {
          faults.push(`#856 stale memory services text unexpected: ${srvStale}`);
        }
        await page.locator('[data-mem-tab-btn="tools"]').click();
        const toolsStale = await page.locator('[data-mem-box]').textContent();
        if (!toolsStale.includes('Memory by tool · stale')) {
          faults.push(`#856 stale memory tools text unexpected: ${toolsStale}`);
        }

        for (const d of diag.all()) faults.push(`states-behavior: ${d}`);
        await ctx.close();
        checks.r3r4r6AndEscaping = 'ok';
      } finally {
        await srv.close();
      }
    }
  } finally {
    await browser.close();
  }
  return { faults, report: { checks, faults: faults.length } };
}

async function runReadings() {
  const faults = [];
  const { chromium } = loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  const srv = await startServer({ env: { ...process.env, [FIXTURE_ENV_VAR]: 'test' } });
  const q = '?fixture=' + FIXTURE_VERSION;
  try {
    const doc = buildSystemPayload();
    const boot = doc.disks['/boot'];
    Object.assign(boot, { used_percent: 79.9, level: 'PASS' });
    srv.setPayload(doc);
    const { ctx, page, diag } = await openPage(browser, srv.baseUrl, [390, 844], '/system/machine' + q);
    const bootText = page.locator('[data-disk-mount="/boot"] .dv');
    const cpu = await page.locator('[data-psi="cpu"]').textContent();
    if (/full/.test(cpu) || !/load 1.2/.test(cpu)) faults.push('null CPU full should stay absent while load is present');
    if (!(await bootText.textContent()).startsWith('79.9%') || await page.locator('[data-disk-mount="/boot"] .dv:is(.t-warn, .t-danger)').count()) {
      faults.push('/boot just below 80% looked like it passed the mark');
    }
    Object.assign(boot, { used_percent: 94.9, level: 'WARN' });
    await page.locator('[data-sys-refresh]').click();
    await page.getByText(/^94\.9% · /).waitFor();
    if (!await page.locator('[data-disk-mount="/boot"] .dv.t-warn:not(.t-danger)').count()) {
      faults.push('/boot just below 95% lost the warning verdict');
    }

    doc.tailnet.nodes.edge = { checked: true, online: false, last_seen: chinaHmToEpoch('14:04') };
    doc.monitor_findings.items = doc.monitor_findings.items.filter(f => f.key !== 'dev/reboot-pending');
    const cert = doc.monitor_findings.items.find(f => f.key === 'edge/certificate');
    Object.assign(cert, { level: 'FAIL', detail: 'exit 1', words: 'wildcard certificate · exit 1' });
    await page.goto(srv.baseUrl + '/system/forge' + q);
    await waitForPageReady(page);
    if (await page.locator('.pipe-step').last().textContent() !== 'reboot not collected') faults.push('missing reboot finding looked clear');
    const edge = page.locator('[data-node-pick="edge"]');
    const fit = await edge.evaluate(node => {
      const rect = node.querySelector('rect').getBoundingClientRect();
      const svg = node.ownerSVGElement.getBoundingClientRect();
      const inside = (a, b) => a.left >= b.left && a.right <= b.right && a.top >= b.top && a.bottom <= b.bottom;
      const lines = [...node.querySelectorAll('text')];
      return { lines: lines.map(t => t.textContent), fits: inside(rect, svg) && lines.every(el => inside(el.getBoundingClientRect(), rect)) };
    });
    const devText = await page.locator('[data-node-pick="dev"]').textContent();
    if (!devText.includes('5.0.145')) faults.push('390px dev node lost its OS version: ' + devText);
    if (!fit.fits || !fit.lines.includes('offline · seen 14:04') || !fit.lines.includes('0.1.3')
        || fit.lines.some(line => line.includes('5.0.145'))) {
      faults.push('390px edge node lost state, last seen or independent version ' + JSON.stringify(fit));
    }
    await edge.click();
    const certStatus = page.locator('aside.drw dd.hb-dd').first();
    if (!await certStatus.locator('.p-danger').getByText('wildcard certificate · exit 1', { exact: true }).count()) {
      faults.push('certificate FAIL did not use the published verdict and words');
    }
    Object.assign(cert, { level: 'UNKNOWN', detail: 'unreadable PEM', words: 'wildcard certificate · unreadable PEM' });
    const reboot = {
      key: 'dev/reboot-pending', level: 'UNKNOWN', detail: 'status unavailable',
      words: 'reboot for a new kernel · status unavailable', judged_at: doc.monitor_findings.sweep_at,
    };
    doc.monitor_findings.items.push(reboot);
    await page.goto(srv.baseUrl + '/system/ce-edge' + q);
    await waitForPageReady(page);
    if (!await certStatus.locator('.p-unknown').getByText('wildcard certificate · unreadable PEM', { exact: true }).count()) {
      faults.push('certificate UNKNOWN did not use the published verdict and words');
    }
    await page.goto(srv.baseUrl + '/system/forge' + q);
    await waitForPageReady(page);
    if (await page.locator('.pipe-step').last().textContent() !== 'reboot unknown') faults.push('UNKNOWN reboot finding looked clear');
    Object.assign(reboot, {
      level: 'PASS', detail: 'running the installed kernel', words: 'reboot for a new kernel · running the installed kernel',
    });
    await page.locator('[data-sys-refresh]').click();
    await page.getByText('reboot none', { exact: true }).waitFor();
    const invalidKey = { level: 'WARN', words: 'failed unit listed', judged_at: doc.monitor_findings.sweep_at };
    const invalidKeys = ['a'.repeat(32) + '/' + 'b'.repeat(152), 'dev/failed-units\n', 'dev/failed unit'];
    doc.monitor_findings.items.push(...invalidKeys.map(key => ({ ...invalidKey, key })));
    await page.locator('[data-sys-refresh]').click();
    const needs = page.locator('[data-sys-needs][data-findings-state="partial"]');
    await needs.getByText('3 findings were omitted or malformed', { exact: false }).waitFor();
    if (await needs.locator('[data-finding]').count()) faults.push('invalid key was treated as a complete finding');
    doc.monitor_findings.items.splice(-invalidKeys.length);

    // The API boundary is tested separately. Here the guarded server supplies malformed rows directly to the adapter.
    delete cert.words;
    Object.assign(cert, { level: 'FAIL', detail: 'exit 127' });
    doc.monitor_findings.items.find(f => f.key === 'edge/tls-renewal').words = ' \t\n\x00';
    doc.monitor_findings.items.find(f => f.key === 'edge/nginx').words = 127;
    await page.goto(srv.baseUrl + '/system/ce-edge' + q);
    await waitForPageReady(page);
    if (!(await needs.textContent()).includes('3 findings were omitted or malformed')
        || await needs.locator('[data-finding]').count()
        || await page.getByText('wildcard certificate · exit 127', { exact: true }).count()
        || !await certStatus.locator('.p-unknown').getByText('partial', { exact: true }).count()) {
      faults.push('missing or unusable words did not give partial coverage and an unknown certificate without a synthesized label');
    }
    const picDir = process.env.RUNNER_TEMP ? join(process.env.RUNNER_TEMP, 'issue-555-pictures') : '';
  if (picDir) mkdirSync(picDir, { recursive: true });
  const isExpectedSseAbort = d =>
      d.includes('/api/om/comms/stream?scope=links') && d.includes('net::ERR_ABORTED');
    faults.push(...diag.all().filter(d => !isExpectedSseAbort(d)));
    await ctx.close();
  } finally {
    await browser.close();
    await srv.close();
  }
  return { faults, report: { bootMarks: [80, 95], narrowEdgeWidth: 390, faults: faults.length } };
}

// Chromium reaches the actual authenticated Python HTTP server through its test Unix socket.
async function runServedIsolation({ socketPath, host, login, peer, keys, publishedWords }) {
  if (fixtureGateStatus().mode !== 'test') throw new Error('served isolation is test-only');
  const hits = [];
  const proxy = createServer((req, res) => {
    const headers = { host, 'tailscale-user-login': login, 'x-forwarded-for': peer };
    for (const name of ['cookie', 'x-om-csrf', 'accept-encoding']) {
      if (req.headers[name]) headers[name] = req.headers[name];
    }
    const upstream = httpRequest({ socketPath, method: req.method, path: req.url, headers }, reply => {
      hits.push({ path: req.url, status: reply.statusCode, encoding: reply.headers['content-encoding'] });
      res.writeHead(reply.statusCode, reply.headers);
      reply.pipe(res);
    });
    upstream.on('error', () => {
      if (!res.headersSent && !res.destroyed) res.writeHead(502).end();
    });
    res.on('close', () => upstream.destroy());
    req.pipe(upstream);
  });
  await new Promise((ok, bad) => { proxy.once('error', bad); proxy.listen(0, '127.0.0.1', ok); });
  const base = 'http://127.0.0.1:' + proxy.address().port;
  const { chromium } = loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  const input = createInterface({ input: process.stdin });
  const nextSignal = new Promise((resolve, reject) => {
    const onLine = line => {
      input.off('close', onClose);
      resolve(line);
    };
    const onClose = () => {
      input.off('line', onLine);
      reject(new Error('stdin closed before tailnet-held'));
    };
    input.once('line', onLine);
    input.once('close', onClose);
  });
  nextSignal.catch(() => {});
  const faults = [];
  try {
    const violations = [];
    const ctx = await createGuardedContext(browser, base, { viewport: { width: 1440, height: 900 } }, {
      onViolation: m => violations.push(m),
    });
    const system = await ctx.newPage();
    const systemDiag = attachPageDiagnostics(system, { originViolations: violations });
    await system.goto(base + '/system/forge', { waitUntil: 'domcontentloaded' });
    const signal = await nextSignal;
    if (signal !== 'tailnet-held') throw new Error('test did not hold the System tailnet read: ' + String(signal));
    await system.locator('[data-sys-loading]').waitFor({ timeout: 5000 });

    const machine = await ctx.newPage();
    const machineDiag = attachPageDiagnostics(machine);
    await machine.goto(base + '/system/machine', { waitUntil: 'domcontentloaded' });
    await machine.locator('[data-ram-panel] .fchart-legend').waitFor({ timeout: 5000 });
    const read = async () => ({
      ram: await machine.locator('[data-ram-panel]').textContent(),
      cpu: await machine.locator('[data-psi="cpu"]').textContent(),
      boot: await machine.locator('[data-disk-mount="/boot"]').textContent(),
    });
    const first = await read();
    if (!/25 of 62 GiB/.test(first.ram) || !/load 1.2.*full 0.7%[\s\S]*4%some, 60 s/.test(first.cpu)
        || !/5% · .* free/.test(first.boot)) faults.push('Machine readings while System held: ' + JSON.stringify(first));
    const refreshed = machine.waitForResponse(response => new URL(response.url()).search === '?view=machine');
    await machine.locator('[data-sys-refresh]').click();
    await refreshed;
    await machine.locator('[data-sys-refresh]:enabled').waitFor({ timeout: 5000 });
    const second = await read();
    if (JSON.stringify(first) !== JSON.stringify(second)) faults.push('Refresh changed the cached local readings');
    if (!await system.locator('[data-sys-loading]').isVisible()) faults.push('System finished before its held tailnet read was released');
    const api = hits.filter(h => h.path.startsWith('/api/system'));
    if (api.length !== 2 || api.some(h => h.path !== '/api/system?view=machine' || h.status !== 200 || h.encoding)) {
      faults.push('expected two authenticated identity-encoded local views during the hold ' + JSON.stringify(api));
    }
    const systemResponse = system.waitForResponse(response => new URL(response.url()).pathname === '/api/system');
    console.log('machine-rendered');

    const { monitor_findings: monitor } = await (await systemResponse).json();
    const apiKeys = monitor.items.map(row => row.key).sort();
    if (monitor.status !== 'complete' || monitor.incomplete || monitor.omitted !== 0
        || JSON.stringify(apiKeys) !== JSON.stringify(Object.keys(publishedWords).sort())
        || monitor.items.some(row => row.words !== publishedWords[row.key])) {
      faults.push('System API changed the published keys, words or coverage ' + JSON.stringify(monitor));
    }
    await system.locator('.topo-svg').waitFor({ timeout: 10000 });
    const findings = system.locator('[data-sys-needs] [data-finding]');
    const rendered = await findings.evaluateAll(cards => cards.map(card => ({
      key: card.dataset.finding,
      words: card.querySelector('.wait-card-title').textContent,
    })));
    const actualKeys = rendered.map(card => card.key).sort();
    if (JSON.stringify(actualKeys) !== JSON.stringify([...keys].sort())) faults.push('System cards changed producer keys or scope ' + JSON.stringify(actualKeys));
    if (rendered.some(card => card.words !== publishedWords[card.key])) {
      faults.push('System cards changed the stored words ' + JSON.stringify(rendered));
    }
    const needs = system.locator('[data-sys-needs]');
    if (await needs.getAttribute('data-needs-look') !== String(keys.length)) {
      faults.push('System Needs a look count did not match expected keys ' + String(keys.length));
    }
    faults.push(...systemDiag.all(), ...machineDiag.all());
  } finally {
    input.close();
    await browser.close();
    await new Promise(done => { proxy.closeAllConnections(); proxy.close(done); });
  }
  return { faults, report: { machineReadAndRefreshWhileHeld: true, renderedKeys: keys.length, faults: faults.length } };
}

async function runTopology() {
  const faults = [];
  const { chromium } = loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  const trusted = { ...process.env, [FIXTURE_ENV_VAR]: 'test' };
  const q = '?fixture=' + FIXTURE_VERSION;
  const epoch1618 = FIXTURE_CLOCK.epochMs / 1000;
  const picDir = process.env.RUNNER_TEMP ? join(process.env.RUNNER_TEMP, 'issue-555-pictures') : '';
  if (picDir) mkdirSync(picDir, { recursive: true });
  const isExpectedSseAbort = d =>
    d.includes('/api/om/comms/stream?scope=links') && d.includes('net::ERR_ABORTED');
  const viewports = [
    ['narrow', [390, 844], 'top to bottom'],
    ['middle', [768, 1024], 'top to bottom'],
    ['wide', [1440, 900], 'left to right'],
  ];
  const baseDeployment = {
    dev: 'hub-box',
    workstations: ['ws-alpha', 'ws-beta'],
    viewer: 'viewer.example.test',
    preview: 'preview.example.test',
    reservedLabels: [],
    lanExample: '198.51.100.57',
  };
  const makePayload = (hasGateway, edge, edgeAt) => {
    const doc = buildSystemPayload({ variant: 'default' });
    doc.tailnet = {
      checked: true,
      nodes: {
        dev: { checked: true, online: true, last_seen: epoch1618 },
        ...(hasGateway ? { edge: { checked: true, online: true, last_seen: epoch1618 } } : {}),
        'ws-alpha': { checked: true, online: true, last_seen: epoch1618 },
        'ws-beta': { checked: true, online: false, last_seen: chinaHmToEpoch('14:04') },
        fold: { checked: true, online: true, last_seen: epoch1618 },
      },
    };
    doc.releases = { available: true, dev: '5.0.208', orca: '1.12.1', edge, edge_at: edgeAt };
    return doc;
  };
  const probeTopology = page => page.evaluate(() => {
    const svg = document.querySelector('.topo-svg');
    const privRect = svg?.querySelector('[data-topo-zone="private"]')?.getBoundingClientRect() || null;
    const pubRect = svg?.querySelector('[data-topo-zone="public"]')?.getBoundingClientRect() || null;
    const viewerG = svg?.querySelector('[data-topo-node="viewer"]');
    const previewsG = svg?.querySelector('[data-topo-node="previews"]');
    const edgeG = svg?.querySelector('[data-node-pick="edge"]');
    const devG = svg?.querySelector('[data-node-pick="dev"]');
    const box = g => g?.querySelector('rect')?.getBoundingClientRect() || null;
    const inside = (a, b) => Boolean(a && b && a.left >= b.left - 0.5 && a.right <= b.right + 0.5 && a.top >= b.top - 0.5 && a.bottom <= b.bottom + 0.5);
    const overlaps = (a, b) => Boolean(a && b && a.left < b.right - 0.5 && a.right > b.left + 0.5 && a.top < b.bottom - 0.5 && a.bottom > b.top + 0.5);
    const nodeGroups = [...(svg?.querySelectorAll('g[transform]') || [])].filter(g => g.querySelector(':scope > rect.n'));
    const nodeRects = nodeGroups.map(g => g.querySelector(':scope > rect.n').getBoundingClientRect());
    let anyOverlap = false;
    for (let i = 0; i < nodeRects.length; i++) {
      for (let j = i + 1; j < nodeRects.length; j++) {
        if (overlaps(nodeRects[i], nodeRects[j])) anyOverlap = true;
      }
    }
    const textFits = nodeGroups.every(g => {
      const r = g.querySelector(':scope > rect.n').getBoundingClientRect();
      return [...g.querySelectorAll(':scope > text')].every(t => inside(t.getBoundingClientRect(), r));
    });
    const viewerBox = box(viewerG);
    const previewsBox = box(previewsG);
    const edgeBox = box(edgeG);
    return {
      aria: svg?.getAttribute('aria-label') || '',
      hasPrivate: Boolean(privRect),
      hasPublic: Boolean(pubRect),
      hasEdge: Boolean(edgeG),
      hasPreviews: Boolean(previewsG),
      hasDevViewerLink: Boolean(svg?.querySelector('[data-topo-link="dev-viewer"]')),
      hasDevEdgeLink: Boolean(svg?.querySelector('[data-topo-link="dev-edge"]')),
      hasEdgePreviewsLink: Boolean(svg?.querySelector('[data-topo-link="edge-previews"]')),
      viewerInPrivate: inside(viewerBox, privRect),
      viewerInPublic: overlaps(viewerBox, pubRect),
      edgeInPrivate: inside(edgeBox, privRect),
      previewsInPublic: inside(previewsBox, pubRect),
      viewerText: viewerG?.textContent.replace(/\s+/g, ' ').trim() || '',
      edgeText: edgeG?.textContent.replace(/\s+/g, ' ').trim() || '',
      devText: devG?.textContent.replace(/\s+/g, ' ').trim() || '',
      anyOverlap,
      textFits,
      sideBars: svg?.querySelectorAll('rect[width="3"]').length || 0,
      overflowX: document.documentElement.scrollWidth > window.innerWidth + 1,
    };
  });

  try {
    // 1. With gateway: fresh, old (hours & days), and missing readings across narrow, middle, wide.
    {
      const srv = await startServer({ env: trusted, deployment: { ...baseDeployment, edge: 'gw-box' } });
      try {
        const cases = [
          ['fresh', '0.1.4', epoch1618 - 300, '0.1.4', false, 'gw-box 0.1.4'],
          ['old-hours', '0.1.4', epoch1618 - 3 * 3600, '0.1.4 · 3 h ago', true, 'gw-box 0.1.4 · 3 h ago'],
          ['old-days', '0.1.4', epoch1618 - 2 * 86400, '0.1.4 · 2 d ago', true, 'gw-box 0.1.4 · 2 d ago'],
          ['missing', null, null, 'not collected', false, 'not collected'],
        ];
        for (const [vpName, screen, orient] of viewports) {
          for (const [caseName, ver, at, wantEdge, wantAge, wantDrawer] of cases) {
            srv.setPayload(makePayload(true, ver, at));
            const { ctx, page, diag } = await openPage(browser, srv.baseUrl, screen, '/system' + q);
            try {
              const tag = `with-gw/${vpName}/${caseName}`;
              const info = await probeTopology(page);
              if (!info.hasPrivate || !info.hasPublic || !info.hasEdge || !info.hasPreviews) {
                faults.push(`${tag}: missing zone or node: ${JSON.stringify(info)}`);
              }
              if (!info.viewerInPrivate || info.viewerInPublic || !info.hasDevViewerLink) {
                faults.push(`${tag}: viewer not in private zone attached to dev: ${JSON.stringify(info)}`);
              }
              if (!info.edgeInPrivate || !info.previewsInPublic || !info.hasDevEdgeLink || !info.hasEdgePreviewsLink) {
                faults.push(`${tag}: gateway or previews zone/link wrong: ${JSON.stringify(info)}`);
              }
              if (!info.viewerText.includes('https://viewer.example.test') || !info.viewerText.includes('wildcard certificate')) {
                faults.push(`${tag}: viewer box missing address or certificate line: ${info.viewerText}`);
              }
              if (!info.devText.includes('5.0.208')) faults.push(`${tag}: dev box missing OS version: ${info.devText}`);
              if (!info.edgeText.includes(wantEdge) || info.edgeText.includes('5.0.208')) {
                faults.push(`${tag}: gateway box expected ${wantEdge} without OS version, got ${info.edgeText}`);
              }
              if (!wantAge && /\bago\b/.test(info.edgeText)) {
                faults.push(`${tag}: unexpected age on non-old reading: ${info.edgeText}`);
              }
              if (info.anyOverlap || !info.textFits || info.overflowX || info.sideBars !== 0) {
                faults.push(`${tag}: overlap/clip/overflow/sideBars: ${JSON.stringify(info)}`);
              }
              if (caseName === 'fresh' && vpName === 'wide') {
                const hasEdgeFinding = await page.locator('[data-finding="edge/reboot-pending"]').count();
                if (hasEdgeFinding !== 1) faults.push(`${tag}: expected edge/reboot-pending finding with gateway`);
              }
              if (!info.aria.includes(orient) || !info.aria.includes('Private tailnet') || !info.aria.includes('private viewer')
                  || !info.aria.includes('gateway') || !info.aria.includes('Public internet: previews through the gateway')) {
                faults.push(`${tag}: aria-label mismatch: ${info.aria}`);
              }
              // Open gateway detail drawer on wide and narrow to verify c2 & c3 there too.
              if (vpName !== 'middle') {
                await page.locator('[data-node-pick="edge"]').click();
                const drawerText = await page.locator('aside.drw').textContent();
                if (!drawerText.includes(wantDrawer) || drawerText.includes('5.0.208')) {
                  faults.push(`${tag}: gateway drawer expected ${wantDrawer} without OS version, got ${drawerText}`);
                }
                if (!wantAge && /\bago\b/.test(drawerText)) {
                  faults.push(`${tag}: gateway drawer showed age on non-old reading: ${drawerText}`);
                }
              }
              for (const d of diag.all().filter(x => !isExpectedSseAbort(x))) faults.push(`${tag}: ${d}`);
            } finally {
              await ctx.close();
            }
          }
        }
        // Point B: online gateway with an edge/ FAIL finding must show cross + red in both narrow and wide layouts.
        {
          const failDoc = makePayload(true, '0.1.4', epoch1618 - 300);
          const nginx = failDoc.monitor_findings.items.find(it => it.key === 'edge/nginx');
          if (nginx) Object.assign(nginx, { level: 'FAIL', detail: 'inactive', words: 'nginx service · inactive' });
          srv.setPayload(failDoc);
          for (const [vpName, screen] of [['narrow', [390, 844]], ['wide', [1440, 900]]]) {
            const { ctx, page, diag } = await openPage(browser, srv.baseUrl, screen, '/system' + q);
            try {
              const failCheck = await page.evaluate(() => {
                const edgeG = document.querySelector('[data-node-pick="edge"]');
                const cross = edgeG?.querySelector('use[data-sg="danger"]');
                const redText = [...(edgeG?.querySelectorAll('text.ns') || [])].find(t => t.getAttribute('fill') === '#f07178');
                return {
                  hasRedCross: Boolean(cross && cross.getAttribute('fill') === '#f07178'),
                  redText: redText?.textContent || '',
                  sideBars: document.querySelectorAll('.topo-svg rect[width="3"]').length,
                };
              });
              if (!failCheck.hasRedCross || !failCheck.redText.includes('0.1.4') || failCheck.sideBars !== 0) {
                faults.push(`edge-fail/${vpName}: expected red cross + red version line without side bars, got ${JSON.stringify(failCheck)}`);
              }
              for (const d of diag.all().filter(x => !isExpectedSseAbort(x))) faults.push(`edge-fail/${vpName}: ${d}`);
            } finally {
              await ctx.close();
            }
          }
        }
        // Verify latency chips stay on their links and touch neither viewer, gateway, nor hub in online and offline states across narrow and wide layouts.
        for (const [edgeState, online] of [['online', true], ['offline', false]]) {
          const latDoc = makePayload(true, '0.1.4', epoch1618 - 300);
          if (!online) {
            latDoc.tailnet.nodes.edge = { checked: true, online: false, last_seen: chinaHmToEpoch('14:04') };
          }
          srv.setPayload(latDoc);
          srv.setLatencyEvents([
            ['latency_snapshot', {
              type: 'snapshot', status: 'ok', reason: '', ts: epoch1618,
              interval_s: 2, warn_ms: 150, max_samples: 150,
              links: {
                'ws-alpha': { key: 'ws-alpha', label: 'ws-alpha', name: 'ws-alpha ↔ dev', state: 'live', current_ms: 12, last_ok_ms: 12, last_ok_at: epoch1618, reason: '', samples: [12, 12] },
                'ws-beta': { key: 'ws-beta', label: 'ws-beta', name: 'ws-beta ↔ dev', state: 'offline', current_ms: null, last_ok_ms: null, last_ok_at: null, reason: 'timeout', samples: [null] },
                fold: { key: 'fold', label: 'phone', name: 'phone ↔ dev', state: 'live', current_ms: 28, last_ok_ms: 28, last_ok_at: epoch1618, reason: '', samples: [28, 28] },
                edge: online
                  ? { key: 'edge', label: 'gw-box', name: 'dev ↔ gw-box', state: 'live', current_ms: 4, last_ok_ms: 4, last_ok_at: epoch1618, reason: '', samples: [4, 4] }
                  : { key: 'edge', label: 'gw-box', name: 'dev ↔ gw-box', state: 'offline', current_ms: null, last_ok_ms: null, last_ok_at: null, reason: 'timeout', samples: [null] },
              },
            }],
          ]);
          for (const [vpName, screen] of [['narrow', [390, 844]], ['wide', [1440, 900]]]) {
            const { ctx, page, diag } = await openPage(browser, srv.baseUrl, screen, '/system' + q);
            try {
              await page.waitForSelector('.lat-chip[data-lat-link="edge"]', { timeout: 3000 });
              const chipOk = await page.evaluate(() => {
                const svg = document.querySelector('.topo-svg')?.getBoundingClientRect();
                const chip = document.querySelector('.lat-chip[data-lat-link="edge"]')?.getBoundingClientRect();
                const viewer = document.querySelector('[data-topo-node="viewer"] rect.n')?.getBoundingClientRect();
                const edgeBox = document.querySelector('[data-node-pick="edge"] rect.n')?.getBoundingClientRect();
                const hubBox = document.querySelector('[data-node-pick="dev"] rect.n')?.getBoundingClientRect();
                const inside = (a, b) => Boolean(a && b && a.left >= b.left - 1 && a.right <= b.right + 1 && a.top >= b.top - 1 && a.bottom <= b.bottom + 1);
                const touches = (a, b) => Boolean(a && b && a.left < b.right + 0.5 && a.right > b.left - 0.5 && a.top < b.bottom + 0.5 && a.bottom > b.top - 0.5);
                return {
                  inSvg: inside(chip, svg),
                  hitsViewer: touches(chip, viewer),
                  hitsEdge: touches(chip, edgeBox),
                  hitsHub: touches(chip, hubBox),
                  count: document.querySelectorAll('.lat-chip[data-lat-link]').length,
                };
              });
              if (!chipOk.inSvg || chipOk.hitsViewer || chipOk.hitsEdge || chipOk.hitsHub || chipOk.count !== 4) {
                faults.push(`latency/${edgeState}/${vpName}: chip placement failed: ${JSON.stringify(chipOk)}`);
              }
              if (picDir && edgeState === 'online' && (vpName === 'wide' || vpName === 'narrow')) {
                await page.screenshot({ path: join(picDir, `system-${vpName}.png`) });
              }
              if (picDir && edgeState === 'offline' && vpName === 'narrow') {
                await page.screenshot({ path: join(picDir, 'system-narrow-offline.png') });
              }
              for (const d of diag.all().filter(x => !isExpectedSseAbort(x))) faults.push(`latency/${edgeState}/${vpName}: ${d}`);
            } finally {
              await ctx.close();
            }
          }
        }
      } finally {
        await srv.close();
      }
    }

    // 2. Without gateway: no public zone, no empty hole, no loose line, viewer stays in private zone attached to dev,
    // and edge/* monitor findings are omitted from Needs a look (count, status, empty state).
    {
      const srv = await startServer({ env: trusted, deployment: { ...baseDeployment, edge: '' } });
      try {
        const noGwDoc = makePayload(false, null, null);
        noGwDoc.monitor_findings.items.push({
          key: 'edge/reachable', level: 'UNKNOWN', detail: 'not observed: gateway not configured',
          words: 'gateway reachability · not observed: gateway not configured',
          judged_at: noGwDoc.monitor_findings.sweep_at,
        });
        srv.setPayload(noGwDoc);
        for (const [vpName, screen, orient] of viewports) {
          const { ctx, page, diag } = await openPage(browser, srv.baseUrl, screen, '/system' + q);
          try {
            const tag = `no-gw/${vpName}`;
            const info = await probeTopology(page);
            if (!info.hasPrivate || info.hasPublic || info.hasEdge || info.hasPreviews) {
              faults.push(`${tag}: unexpected public zone, gateway or previews: ${JSON.stringify(info)}`);
            }
            if (!info.viewerInPrivate || !info.hasDevViewerLink || info.hasDevEdgeLink || info.hasEdgePreviewsLink) {
              faults.push(`${tag}: viewer/link geometry wrong without gateway: ${JSON.stringify(info)}`);
            }
            if (!info.viewerText.includes('https://viewer.example.test') || !info.viewerText.includes('wildcard certificate')) {
              faults.push(`${tag}: viewer box missing address or certificate line: ${info.viewerText}`);
            }
            if (info.anyOverlap || !info.textFits || info.overflowX || info.sideBars !== 0) {
              faults.push(`${tag}: overlap/clip/overflow/sideBars: ${JSON.stringify(info)}`);
            }
            if (!info.aria.includes(orient) || !info.aria.includes('Private tailnet') || !info.aria.includes('private viewer')
                || /gateway|Public internet|previews/i.test(info.aria)) {
              faults.push(`${tag}: aria-label mismatch without gateway: ${info.aria}`);
            }
            const needsCheck = await page.evaluate(() => ({
              edgeCards: document.querySelectorAll('[data-finding^="edge/"]').length,
              totalCards: document.querySelectorAll('[data-finding]').length,
              needsAttr: document.querySelector('[data-sys-needs]')?.dataset.needsLook || '',
              barStatus: document.querySelector('.utb-status')?.textContent.trim() || '',
            }));
            if (needsCheck.edgeCards !== 0 || needsCheck.totalCards !== 2 || needsCheck.needsAttr !== '2'
                || !needsCheck.barStatus.includes('2 need a look')) {
              faults.push(`${tag}: edge/* findings leaked into Needs a look: ${JSON.stringify(needsCheck)}`);
            }
            if (picDir && vpName === 'wide') {
              await page.screenshot({ path: join(picDir, 'system-wide-no-gateway.png') });
            }
            for (const d of diag.all().filter(x => !isExpectedSseAbort(x))) faults.push(`${tag}: ${d}`);
          } finally {
            await ctx.close();
          }
        }
        // Without a gateway and with only edge/* actionable findings, Needs a look must say nothing needs a look.
        const noGwClear = makePayload(false, null, null);
        noGwClear.monitor_findings.items = [
          { key: 'dev/disk:/', level: 'PASS', detail: '45.0% used', words: 'disk space on / · 45.0% used', judged_at: noGwClear.monitor_findings.sweep_at },
          { key: 'edge/reachable', level: 'UNKNOWN', detail: 'not observed', words: 'gateway reachability · not observed', judged_at: noGwClear.monitor_findings.sweep_at },
          { key: 'edge/reboot-pending', level: 'INFO', detail: 'reboot when convenient', words: 'reboot for a new kernel · reboot when convenient', judged_at: noGwClear.monitor_findings.sweep_at },
        ];
        srv.setPayload(noGwClear);
        const { ctx, page, diag } = await openPage(browser, srv.baseUrl, [1440, 900], '/system' + q);
        try {
          const clearCheck = await page.evaluate(() => ({
            edgeCards: document.querySelectorAll('[data-finding^="edge/"]').length,
            needsAttr: document.querySelector('[data-sys-needs]')?.dataset.needsLook || '',
            needsText: document.querySelector('[data-sys-needs]')?.textContent.replace(/\s+/g, ' ') || '',
            barStatus: document.querySelector('.utb-status')?.textContent.trim() || '',
          }));
          if (clearCheck.edgeCards !== 0 || clearCheck.needsAttr !== 'clear'
              || !clearCheck.needsText.includes('Nothing needs a look')
              || !clearCheck.barStatus.includes('nothing needs a look')) {
            faults.push(`no-gw/clear: expected Nothing needs a look, got ${JSON.stringify(clearCheck)}`);
          }
          for (const d of diag.all().filter(x => !isExpectedSseAbort(x))) faults.push(`no-gw/clear: ${d}`);
        } finally {
          await ctx.close();
        }
      } finally {
        await srv.close();
      }
    }
  } finally {
    await browser.close();
  }
  return { faults, report: { viewports: viewports.length, gatewayCases: 4, noGateway: true, faults: faults.length } };
}

const cmd = process.argv[2] || '';
let result;
if (cmd === 'layout') result = await runLayout();
else if (cmd === 'layout-system') result = await runLayout(['system']);
else if (cmd === 'layout-machine') result = await runLayout(['machine']);
else if (cmd === 'align') result = await runAlign(['system', 'machine']);
else if (cmd === 'align-system') result = await runAlign(['system']);
else if (cmd === 'align-machine') result = await runAlign(['machine']);
else if (cmd === 'first-paint') result = await runFirstPaint();
else if (cmd === 'behavior') result = await runBehavior();
else if (cmd === 'readings') result = await runReadings();
else if (cmd === 'topology') result = await runTopology();
else if (cmd === 'served-isolation') result = await runServedIsolation(JSON.parse(process.argv[3]));
else {
  console.error('usage: node tests/ui/system.mjs <layout[-system|-machine]|align[-system|-machine]|first-paint|behavior|readings|topology|served-isolation>');
  process.exit(2);
}

console.log(JSON.stringify(result.report, null, 2));
if (result.faults.length) {
  for (const f of result.faults) console.error('FAULT:', f);
  process.exit(1);
}
