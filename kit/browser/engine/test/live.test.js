'use strict';
// LIVE (real machine): only with CE_LIVE_TESTS=1. Starts Xvfb on a free display, the test launcher
// with /usr/lib/chromium/chromium --remote-debugging-pipe and a scratch profile, a localhost
// fixture site, and the engine; drives every engine mechanism against the real browser; then
// stops everything it started. CE_LIVE_REPORT=FILE writes the observations as JSON.

const { describe, test, before, after } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { EngineProcess, initParams, tmpdir, modules } = require('./support/harness');
const { modulesDir } = require('../lib/modules');
const live = require('./live/support');
const fixtureSite = require('./live/fixture-server');
const { spawn } = require('node:child_process');

const LIVE = process.env.CE_LIVE_TESTS === '1';
const SECRET = 'CE-live-synthetic-Secret-58Kq';
const FIXTURE_EXT_ID = 'kkanpimmkdbekkkkppmhhahfmbhcjgce';
const observations = {};
const note = (key, value) => { observations[key] = value; };

describe('LIVE certificate security regressions with private Chromium', { skip: !LIVE && 'live test: set CE_LIVE_TESTS=1' }, () => {
  async function certificateRegression(mode) {
    const child = spawn('unshare', ['-Urmn', process.execPath, path.join(__dirname, 'live', 'certificates.js'), mode],
      { env: { ...process.env, CE_ENGINE_TEST_TMP: fs.realpathSync(process.env.CE_ENGINE_TEST_TMP || os.tmpdir()) },
        stdio: ['ignore', 'pipe', 'pipe'], detached: true });
    let output = '';
    child.stdout.on('data', d => { output += d; });
    child.stderr.on('data', d => { output += d; });
    const timer = setTimeout(() => { try { process.kill(-child.pid, 'SIGKILL'); } catch { /* already stopped */ } }, 75_000);
    const code = await new Promise((resolve, reject) => { child.once('error', reject); child.once('exit', resolve); });
    clearTimeout(timer);
    assert.equal(code, 0, output);
    return output;
  }
  test('B1: agent Proceed is refused after policy close while Chromium still allows it', { timeout: 60_000 }, async () => {
    const output = await certificateRegression('b1');
    assert.match(output, /B1: closed-window lag confirmed; agent Proceed refused/);
  });
  test('B2: a remembered unrecorded decision in Target.createTarget is closed by the guard', { timeout: 60_000 }, async () => {
    const output = await certificateRegression('b2');
    assert.match(output, /B2: remembered unrecorded decision; three direct-target tabs closed by controller guard/);
  });
  test('R1: headed controller stops in-flight desktop typing before automatic policy open', { timeout: 80_000 }, async () => {
    const output = await certificateRegression('r1');
    assert.match(output, /R1: in-flight desktop typing stopped before automatic policy open; changed leaf not loaded/);
  });
  test('R3: controller and engine release DNS/refused HTTPS errors, retaining real certificate holds', { timeout: 80_000 }, async () => {
    const output = await certificateRegression('r3');
    assert.match(output, /R3: DNS and refused HTTPS errors released both holds; real certificate warning stayed held/);
  });
  test('R2: fresh controllers recover an open policy window and the post-close margin', { timeout: 80_000 }, async () => {
    const output = await certificateRegression('r2');
    assert.match(output, /R2: controller restarts during open window and after close retained the policy hold/);
  });
  test('F1: queued open after close is refused by broker fence; headed input observes margin', { timeout: 80_000 }, async () => {
    const output = await certificateRegression('f1');
    assert.match(output, /F1: queued open fenced after close; zero input during margin and changed-leaf requests/);
  });
  test('Q2: new controller reconciles before queued old open lands', { timeout: 80_000 }, async () => {
    const output = await certificateRegression('q2');
    assert.match(output, /Q2: new controller fenced queued old open; zero input during margin and changed-leaf requests/);
  });
});

describe('LIVE engine against Chromium over the pipe', { skip: !LIVE && 'live test: set CE_LIVE_TESTS=1' }, () => {
  let dir, xvfb, launcher, site, engine, mods, tmpBefore;
  const procs = [];
  let mcpId = 100;

  const mcp = async (session, method, params) => {
    const r = await engine.call('mcp.message', { session, message: { jsonrpc: '2.0', id: ++mcpId, method, params } }, 90_000);
    return r.response;
  };
  const tool = async (session, name, args = {}) => {
    const r = await mcp(session, 'tools/call', { name, arguments: args });
    if (r.error) throw new Error(`${name}: ${r.error.message}`);
    return (r.result.content || []).filter(c => c.type === 'text').map(c => c.text).join('\n');
  };
  const evalIn = async (target, expression, timeoutMs = 10_000) =>
    (await engine.call('cdp.send', { target, method: 'Runtime.evaluate', params: { expression, returnByValue: true, awaitPromise: true }, timeout_ms: timeoutMs })).result.result.value;
  const pages = async () => (await engine.call('engine.status')).targets;
  const pageBy = async pred => (await pages()).find(pred);
  const waitFor = async (fn, ms = 15_000, what = 'condition') => {
    const end = Date.now() + ms;
    while (Date.now() < end) { const v = await fn(); if (v) return v; await live.sleep(150); }
    throw new Error(`${what}: timed out`);
  };
  const newEngine = () => {
    // HOME and TMPDIR point at empty folders: anything the engine writes outside the folders
    // engine.init names shows up there (other processes on the host share /tmp).
    const e = new EngineProcess({ env: { HOME: path.join(dir, 'home'), TMPDIR: path.join(dir, 'proc-tmp') } });
    procs.push(e);
    return e;
  };

  before(async () => {
    mods = modules();
    dir = tmpdir('live');
    for (const d of ['home', 'proc-tmp', 'downloads', 'profile', 'logs']) fs.mkdirSync(path.join(dir, d));
    tmpBefore = new Set(fs.readdirSync(os.tmpdir()));
    xvfb = await live.startXvfb(path.join(dir, 'logs', 'xvfb.log'));
    site = await fixtureSite.start();
    live.seedProfile(path.join(dir, 'profile'), path.join(dir, 'downloads'));
    launcher = await live.startLauncher({ socket: path.join(dir, 'cdp.sock'), profileDir: path.join(dir, 'profile'), display: xvfb.display,
      logFile: path.join(dir, 'logs', 'chromium.log'), modulesDir: modulesDir() });
    note('display', xvfb.display);
    engine = newEngine();
  });

  after(async () => {
    for (const e of procs) { if (e.child.exitCode === null) e.kill(); }
    if (launcher) {
      launcher.proc.kill('SIGTERM');
      await new Promise(r => { if (launcher.proc.exitCode !== null) r(); else launcher.proc.on('exit', r); });
    }
    if (xvfb) xvfb.proc.kill('SIGTERM');
    if (site) await site.close();
    await live.sleep(500);
    const leftovers = launcher && live.alive(launcher.chromiumPid);
    note('chromium_alive_after_cleanup', leftovers);
    if (process.env.CE_LIVE_REPORT) fs.writeFileSync(process.env.CE_LIVE_REPORT, JSON.stringify(observations, null, 2));
    if (!process.env.CE_LIVE_KEEP) fs.rmSync(dir, { recursive: true, force: true });
    assert.equal(leftovers, false, 'Chromium is gone after the launcher stopped');
  });

  test('engine.init attaches over the pipe', async () => {
    const r = await engine.call('engine.init', initParams(dir, launcher.endpoint, {
      allowed_tools: ['browser_navigate', 'browser_snapshot', 'browser_click', 'browser_tabs', 'browser_handle_dialog', 'browser_start_tracing', 'browser_stop_tracing', 'browser_run_code_unsafe'],
      connect_timeout_ms: 30_000,
    }), 60_000);
    note('init', r);
    assert.match(r.browser_version, /^\d+\./);
    assert.equal(r.protocol_version, '1.3');
    assert.ok((await pages()).length >= 1);
  });

  test('mcp: open, new tab, navigate, snapshot, click', async () => {
    await engine.call('mcp.open', { session: 'agent' });
    await mcp('agent', 'initialize', { protocolVersion: '2025-06-18', capabilities: {}, clientInfo: { name: 'live', version: '0' } });
    await engine.call('mcp.message', { session: 'agent', message: { jsonrpc: '2.0', method: 'notifications/initialized' } });
    const tools = (await mcp('agent', 'tools/list')).result.tools.map(t => t.name).sort();
    note('mcp_tools', tools);
    assert.ok(!tools.includes('browser_run_code_unsafe') && !tools.includes('browser_close'));
    const runCode = await mcp('agent', 'tools/call', { name: 'browser_run_code_unsafe', arguments: { code: 'async () => 1' } });
    assert.equal(runCode.error.data.refusal, 'tool_not_allowed');
    const userPagesBefore = (await pages()).map(p => [p.target_id, p.url]);
    await tool('agent', 'browser_tabs', { action: 'new' });
    await tool('agent', 'browser_navigate', { url: `${site.origin}/click` });
    let snap = await tool('agent', 'browser_snapshot');
    const fileRef = /\]\(([^)]+\.(?:yml|yaml|md|txt))\)/.exec(snap);
    if (!/ref=e\d+/.test(snap) && fileRef) snap = fs.readFileSync(path.resolve(path.join(dir, 'out'), fileRef[1]), 'utf8');
    const ref = /button "Press me" \[ref=(e\d+)\]/.exec(snap);
    assert.ok(ref, 'snapshot shows the button with a ref');
    await tool('agent', 'browser_click', { element: 'Press me button', target: ref[1] });
    const clicked = await waitFor(() => pageBy(p => p.url === `${site.origin}/click` && p.title === 'click:done'), 10_000, 'click');
    note('mcp_flow', { snapshot_ref: ref[1], clicked_target: clicked.target_id });
    // The user's existing tab was not navigated by the agent's flow (it used its own new tab).
    for (const [id, url] of userPagesBefore) assert.equal((await pages()).find(p => p.target_id === id)?.url, url);
  });

  test('cdp.send on the browser and on a page; refusals', async () => {
    const v = await engine.call('cdp.send', { target: 'browser', method: 'Browser.getVersion' });
    assert.match(v.result.product, /^Chrome\//);
    const p = await pageBy(x => x.url.endsWith('/click'));
    assert.equal(await evalIn(p.target_id, 'document.getElementById("out").textContent'), 'clicked');
    for (const method of ['Browser.close', 'Browser.crash', 'Browser.crashGpuProcess'])
      assert.equal((await engine.rpc('cdp.send', { target: 'browser', method })).error.data.refusal, 'forbidden_method');
    assert.equal((await engine.rpc('cdp.send', { target: 'browser', method: 'Browser.setDownloadBehavior', params: { behavior: 'allow', downloadPath: dir } })).error.data.refusal, 'forbidden_download_behavior');
    const ctx = (await engine.call('cdp.send', { target: 'browser', method: 'Target.getBrowserContexts' })).result;
    assert.equal((await engine.rpc('cdp.send', { target: 'browser', method: 'Target.disposeBrowserContext', params: { browserContextId: ctx.defaultBrowserContextId } })).error.data.refusal, 'forbidden_default_context');
    note('cdp', { product: v.result.product, sessions_open_after: (await engine.call('engine.status')).cdp_sessions_open });
  });

  test('extensions: load, service-worker logs, reload, trigger action, uninstall', async () => {
    const extDir = path.join(dir, 'ext');
    fs.cpSync(path.join(__dirname, 'live', 'fixtures', 'ext'), extDir, { recursive: true });
    const { id } = await engine.call('ext.load', { path: extDir });
    assert.equal(id, FIXTURE_EXT_ID);
    const v1 = await waitFor(async () => {
      const l = await engine.call('ext.sw_logs', { id });
      return l.entries.some(e => e.kind === 'exception') && l;
    }, 15_000, 'v1 logs');
    note('sw_logs_v1', v1.entries.map(e => `${e.kind}/${e.level}: ${e.text}`));
    assert.equal(v1.entries[0].text, 'service worker attached before its first instruction');
    assert.ok(v1.entries.some(e => e.kind === 'console' && e.level === 'log' && e.text === 'ce-fixture sw started v1'));
    assert.ok(v1.entries.some(e => e.kind === 'console' && e.level === 'error' && e.text === 'ce-fixture sw deliberate error v1'));
    assert.ok(v1.entries.some(e => e.kind === 'exception' && e.text.includes('ce-fixture sw deliberate exception v1')));

    fs.writeFileSync(path.join(extDir, 'sw.js'), fs.readFileSync(path.join(extDir, 'sw.js'), 'utf8').replace("'v1'", "'v2'"));
    assert.deepEqual(await engine.call('ext.reload', { id }), { id });
    const v2 = await waitFor(async () => {
      const l = await engine.call('ext.sw_logs', { id, since: v1.next_seq });
      return l.entries.some(e => e.text === 'ce-fixture sw started v2') && l;
    }, 15_000, 'v2 logs');
    note('sw_logs_after_reload', v2.entries.map(e => `${e.kind}/${e.level}: ${e.text}`));
    // Raw CDP into the extension's service worker (a non-page target).
    const sw = await waitFor(async () => {
      const { result } = await engine.call('cdp.send', { target: 'browser', method: 'Target.getTargets' });
      return result.targetInfos.find(t => t.type === 'service_worker' && t.url === `chrome-extension://${id}/sw.js`);
    }, 10_000, 'service worker target');
    const swVersion = await evalIn(sw.targetId, 'VERSION');
    note('cdp_into_service_worker', { target_type: sw.type, VERSION: swVersion });
    assert.equal(swVersion, 'v2');
    const list = (await engine.call('ext.list')).extensions;
    assert.deepEqual(list.map(e => [e.id, e.enabled]), [[id, true]]);

    const page = await pageBy(p => p.url.endsWith('/click'));
    await engine.call('cdp.send', { target: page.target_id, method: 'Page.bringToFront' });
    const trig = await engine.call('ext.trigger_action', { id, tab_target_id: page.target_id });
    const popup = await waitFor(async () => {
      const { result } = await engine.call('cdp.send', { target: 'browser', method: 'Target.getTargets' });
      return result.targetInfos.find(t => t.url === `chrome-extension://${id}/popup.html`);
    }, 10_000, 'popup');
    note('trigger_action', { tab_target_id: trig.tab_target_id, popup_type: popup.type });

    assert.deepEqual(await engine.call('ext.uninstall', { id }), { uninstalled: true });
    assert.deepEqual((await engine.call('ext.list')).extensions, []);
  });

  test('an attachment navigation in a created browser context is denied', async () => {
    const beforeDownloads = (await engine.call('downloads.list')).downloads.length;
    const beforeFiles = fs.readdirSync(path.join(dir, 'downloads')).sort();
    const { result: ctx } = await engine.call('cdp.send', {
      target: 'browser', method: 'Target.createBrowserContext', params: { disposeOnDetach: true },
    });
    const ctxId = ctx.browserContextId;
    assert.ok(ctxId, 'created browserContextId');
    let tid = null;
    try {
      const { result: created } = await engine.call('cdp.send', {
        target: 'browser', method: 'Target.createTarget',
        params: { url: 'about:blank', browserContextId: ctxId, background: true },
      });
      tid = created.targetId;
      const { result: nav } = await engine.call('cdp.send', {
        target: tid, method: 'Page.navigate', params: { url: `${site.origin}/dl.txt` },
      });
      assert.equal(nav.errorText, 'net::ERR_ABORTED');
      await new Promise(r => setTimeout(r, 500));
      const afterDownloads = (await engine.call('downloads.list')).downloads;
      for (const d of afterDownloads.slice(beforeDownloads)) {
        assert.equal(d.state, 'canceled', 'denied attachment must never complete or stay in_progress');
      }
      assert.deepEqual(fs.readdirSync(path.join(dir, 'downloads')).sort(), beforeFiles);
      assert.match((await engine.call('cdp.send', { target: 'browser', method: 'Browser.getVersion' })).result.product, /^Chrome\//);
    } finally {
      if (tid) await engine.call('cdp.send', { target: 'browser', method: 'Target.closeTarget', params: { targetId: tid } }).catch(() => {});
      await engine.call('cdp.send', { target: 'browser', method: 'Target.disposeBrowserContext', params: { browserContextId: ctxId } }).catch(() => {});
    }
  });

  test('a download lands in the profile folder and is tracked', async () => {
    const page = await pageBy(p => p.url.endsWith('/click'));
    await evalIn(page.target_id, `location.href = '${site.origin}/download'`).catch(() => {});
    await waitFor(() => pageBy(p => p.url === `${site.origin}/download`), 10_000, 'download page');
    const dl = await pageBy(p => p.url === `${site.origin}/download`);
    await evalIn(dl.target_id, 'document.getElementById("dl").click(), 1');
    const done = await engine.waitEvent('event.download', e => e.state === 'completed', 20_000);
    note('download', done.params);
    assert.equal(path.dirname(done.params.file_path), path.join(dir, 'downloads'));
    assert.equal(fs.readFileSync(done.params.file_path, 'utf8'), 'ce engine fixture download\n');
    assert.ok((await engine.call('downloads.list')).downloads.some(d => d.guid === done.params.guid && d.state === 'completed'));
  });

  test('login fields and verified fills, including an origin mismatch and an out-of-process iframe', async () => {
    const page = await pageBy(p => p.url === `${site.origin}/download`);
    const navMark = engine.mark();
    await evalIn(page.target_id, `location.href = '${site.origin}/login'`).catch(() => {});
    const login = await waitFor(() => pageBy(p => p.url === `${site.origin}/login` && p.title.startsWith('login')), 10_000, 'login page');
    const nav = await engine.waitEventAfter(navMark, 'event.navigation', e => e.target_id === login.target_id && e.url === `${site.origin}/login`, 10_000);
    const observed = await engine.call('page.observe', { target_id: login.target_id });
    note('navigation_event', { event: nav.params, observe: observed });
    assert.equal(nav.params.loader_id, observed.loader_id);
    assert.equal(observed.origin, site.origin);
    const oopifTarget = await waitFor(async () => {
      const { result } = await engine.call('cdp.send', { target: 'browser', method: 'Target.getTargets' });
      return result.targetInfos.find(t => t.type === 'iframe' && t.url === `${site.otherOrigin}/frame-login`);
    }, 10_000, 'out-of-process iframe');
    const frames = (await engine.call('page.frames', { target_id: login.target_id })).frames;
    note('frames', frames.map(f => ({ frame_id: f.frame_id, origin: f.security_origin, host_target_id: f.host_target_id === login.target_id ? 'page' : 'oopif' })));
    assert.ok(frames.some(f => f.security_origin === site.otherOrigin && f.host_target_id === oopifTarget.targetId));

    const { fields } = await engine.call('page.login_fields', { target_id: login.target_id });
    note('login_fields', fields.map(f => ({ kind: f.kind, origin: f.origin, attributes: f.attributes, visible: f.visible, enabled: f.enabled, reasons: f.reasons })));
    const user = fields.find(f => f.attributes.id === 'user');
    const pw = fields.find(f => f.attributes.id === 'pw');
    const fpw = fields.find(f => f.origin === site.otherOrigin);
    assert.equal(user.kind, 'username');
    assert.equal(pw.kind, 'password');
    assert.ok(fpw && fpw.kind === 'password');
    assert.ok(!JSON.stringify(fields).includes('fixture-token'), 'no value is reported');
    const base = { target_id: login.target_id, expected_origin: site.origin, loader_id: pw.loader_id, frame_id: pw.frame_id };

    // While an agent records a trace, nothing is filled.
    await tool('agent', 'browser_start_tracing');
    const capture = await engine.rpc('page.fill_secret', { ...base, backend_node_id: pw.backend_node_id, value: SECRET });
    assert.deepEqual(capture.error.data, { refusal: 'capture_active' });
    await tool('agent', 'browser_stop_tracing');

    // The browser window has no focus (no window manager); the fill must still work.
    const mismatch = await engine.rpc('page.fill_secret', { ...base, backend_node_id: pw.backend_node_id, expected_origin: site.otherOrigin, value: SECRET });
    assert.deepEqual(mismatch.error.data, { refusal: 'origin_mismatch' });
    const ok = await engine.call('page.fill_secret', { ...base, backend_node_id: pw.backend_node_id, value: SECRET });
    assert.deepEqual(ok, { filled: true, origin: site.origin, frame_id: pw.frame_id });
    await engine.call('page.fill_secret', { ...base, backend_node_id: user.backend_node_id, value: 'owner@example.test' });
    const title = await waitFor(async () => (await pageBy(p => p.target_id === login.target_id)).title, 5000, 'title');
    note('fill_page_saw', title);
    assert.equal(title, `login u:${'owner@example.test'.length} p:${SECRET.length}`);
    // Filling again replaces the content instead of appending.
    await engine.call('page.fill_secret', { ...base, backend_node_id: pw.backend_node_id, value: SECRET });
    assert.equal((await pageBy(p => p.target_id === login.target_id)).title, `login u:18 p:${SECRET.length}`);

    const framed = await engine.call('page.fill_secret', { target_id: login.target_id, frame_id: fpw.frame_id, backend_node_id: fpw.backend_node_id, expected_origin: site.otherOrigin, loader_id: fpw.loader_id, value: SECRET });
    assert.equal(framed.origin, site.otherOrigin);
    assert.equal(await evalIn(oopifTarget.targetId, 'document.body.dataset.len'), String(SECRET.length));

    const stale = await engine.rpc('page.fill_secret', { ...base, backend_node_id: pw.backend_node_id, loader_id: 'NOT-THE-LOADER', value: SECRET });
    assert.deepEqual(stale.error.data, { refusal: 'navigated' });
    const hiddenOrDisabled = fields.find(f => f.attributes.name === 'login-disabled');
    if (hiddenOrDisabled) assert.deepEqual((await engine.rpc('page.fill_secret', { ...base, backend_node_id: hiddenOrDisabled.backend_node_id, value: SECRET })).error.data, { refusal: 'disabled' });

    // And while a filled value may still be in a page, no trace or recording starts.
    const traceAfter = await mcp('agent', 'tools/call', { name: 'browser_start_tracing', arguments: {} });
    assert.equal(traceAfter.error.data.refusal, 'secret_in_page');

    // What an agent's snapshot shows of the filled fields (recorded, see the report). The agent's
    // current tab is the one these tests keep navigating.
    let snap = await tool('agent', 'browser_snapshot');
    const fileRef = /\]\(([^)]+\.(?:yml|yaml|md|txt))\)/.exec(snap);
    if (fileRef && !snap.includes('textbox')) snap = fs.readFileSync(path.resolve(path.join(dir, 'out'), fileRef[1]), 'utf8');
    note('snapshot_contains_filled_password', snap.includes(SECRET));
    note('snapshot_textbox_lines', snap.split('\n').filter(l => /textbox/.test(l)).map(l => l.split(SECRET).join('<FILLED-SECRET>')));
    // Nothing Playwright MCP wrote to the output folder holds the value either.
    const files = [];
    const walk = d => { for (const e of fs.readdirSync(d, { withFileTypes: true })) e.isDirectory() ? walk(path.join(d, e.name)) : files.push(path.join(d, e.name)); };
    walk(path.join(dir, 'out'));
    const leaking = files.filter(f => fs.readFileSync(f).includes(SECRET));
    note('output_files_checked', { files: files.length, containing_secret: leaking.map(f => path.relative(dir, f)) });
    assert.deepEqual(leaking, []);
    note('snapshot_contains_filled_username', snap.includes('owner@example.test'));
  });

  test('dialogs stay open until an agent tool or a person handles them', async () => {
    const page = await pageBy(p => p.url === `${site.origin}/login`);
    await evalIn(page.target_id, `location.href = '${site.origin}/dialogs'`).catch(() => {});
    const d = await waitFor(() => pageBy(p => p.url === `${site.origin}/dialogs`), 10_000, 'dialogs page');
    const t = d.target_id;
    const out = { steps: [] };
    note('dialogs', out);
    const step = s => out.steps.push(s);

    // alert: stays open, page script is blocked, an MCP agent tool closes it.
    let m = engine.mark();
    await evalIn(t, 'doAlert(), 1');
    await engine.waitEventAfter(m, 'event.dialog', e => e.target_id === t && e.type === 'alert' && e.state === 'opened', 10_000);
    step('alert opened');
    await live.sleep(3000);
    const blocked = await engine.rpc('cdp.send', { target: t, method: 'Runtime.evaluate', params: { expression: '1' }, timeout_ms: 1500 });
    out.alert_open_after_3s = (await engine.call('page.dialogs')).dialogs.some(x => x.target_id === t);
    out.alert_blocks_page_script = blocked.error && blocked.error.data.reason === 'timeout';
    step(`alert still open after 3s: ${out.alert_open_after_3s}, page script blocked: ${out.alert_blocks_page_script}`);
    out.mcp_tabs_before_handle = await tool('agent', 'browser_tabs', { action: 'list' });
    m = engine.mark();
    const handled = await tool('agent', 'browser_handle_dialog', { accept: true });
    out.alert_tool_reply = handled.slice(0, 300);
    await engine.waitEventAfter(m, 'event.dialog', e => e.target_id === t && e.type === 'alert' && e.state === 'closed', 10_000);
    out.alert_closed_by = 'mcp browser_handle_dialog';
    step('alert closed by the agent tool');

    // confirm: dismissed through the engine's own page.handle_dialog.
    await evalIn(t, 'doConfirm(), 1');
    await engine.waitEvent('event.dialog', e => e.target_id === t && e.type === 'confirm' && e.state === 'opened', 10_000);
    await live.sleep(1000);
    await engine.call('page.handle_dialog', { target_id: t, accept: false });
    out.confirm_result = await waitFor(async () => { const x = await pageBy(p => p.target_id === t); return x.title.startsWith('confirm:') && x.title; }, 5000, 'confirm');

    // prompt: the event carries only the message length; the answer goes in.
    await evalIn(t, 'doPrompt(), 1');
    const pe = await engine.waitEvent('event.dialog', e => e.target_id === t && e.type === 'prompt' && e.state === 'opened', 10_000);
    out.prompt_event = pe.params;
    await engine.call('page.handle_dialog', { target_id: t, accept: true, prompt_text: 'typed answer' });
    out.prompt_result = await waitFor(async () => { const x = await pageBy(p => p.target_id === t); return x.title.startsWith('prompt:') && x.title; }, 5000, 'prompt');

    // beforeunload: needs a user gesture (an agent's real click), then a navigation away.
    await evalIn(t, 'window.guard = true, 1');
    await engine.call('cdp.send', { target: t, method: 'Input.dispatchMouseEvent', params: { type: 'mousePressed', x: 20, y: 20, button: 'left', clickCount: 1 } });
    await engine.call('cdp.send', { target: t, method: 'Input.dispatchMouseEvent', params: { type: 'mouseReleased', x: 20, y: 20, button: 'left', clickCount: 1 } });
    await evalIn(t, `setTimeout(() => { location.href = '${site.origin}/'; }, 0), 1`);
    const bu = await engine.waitEvent('event.dialog', e => e.target_id === t && e.type === 'beforeunload' && e.state === 'opened', 10_000).catch(() => null);
    out.beforeunload_opened = !!bu;
    if (bu) {
      await live.sleep(2000);
      out.beforeunload_open_after_2s = (await engine.call('page.dialogs')).dialogs.some(x => x.target_id === t && x.type === 'beforeunload');
      await engine.call('page.handle_dialog', { target_id: t, accept: true });
      out.beforeunload_left_to = (await waitFor(() => pageBy(p => p.target_id === t && p.url === `${site.origin}/`), 10_000, 'left page')).url;
    }

    // A person: alert closed with the keyboard on the screen (XTEST), no tool involved.
    if (live.xtestAvailable()) {
      await evalIn(t, `location.href = '${site.origin}/dialogs'`).catch(() => {});
      await waitFor(() => pageBy(p => p.target_id === t && p.url === `${site.origin}/dialogs` && p.title === 'dialogs'), 10_000, 'back on dialogs');
      m = engine.mark();
      await evalIn(t, 'doAlert(), 1');
      await engine.waitEventAfter(m, 'event.dialog', e => e.target_id === t && e.type === 'alert' && e.state === 'opened', 10_000);
      await live.sleep(1000);
      m = engine.mark();
      out.human_key_sent = live.humanKey(xvfb.display, 'Return');
      const closed = await engine.waitEventAfter(m, 'event.dialog', e => e.target_id === t && e.state === 'closed' && e.type === 'alert', 10_000).catch(() => null);
      out.alert_closed_by_person = !!closed && (await engine.call('page.dialogs')).dialogs.length === 0;
      step(`alert closed by a person (XTEST Return): ${out.alert_closed_by_person}`);
    }
    note('dialogs', out);
    assert.ok(out.alert_open_after_3s && out.alert_blocks_page_script);
    assert.equal(out.confirm_result, 'confirm:false');
    assert.equal(out.prompt_result, 'prompt:typed answer');
    assert.equal(out.prompt_event.message_length, 'fixture prompt'.length);
    assert.ok(!('message' in out.prompt_event));
    assert.equal(out.beforeunload_open_after_2s, true);
    if (live.xtestAvailable()) assert.equal(out.alert_closed_by_person, true);
  });

  test('an engine restart while a dialog is open waits for it, and a person can release it', async () => {
    const t = (await pageBy(p => p.url.startsWith(site.origin))).target_id;
    await evalIn(t, `location.href = '${site.origin}/dialogs'`).catch(() => {});
    await waitFor(() => pageBy(p => p.target_id === t && p.url === `${site.origin}/dialogs`), 10_000, 'dialogs page');
    const m = engine.mark();
    await evalIn(t, 'doAlert(), 1');
    await engine.waitEventAfter(m, 'event.dialog', e => e.target_id === t && e.state === 'opened' && e.type === 'alert', 10_000);
    await engine.call('engine.shutdown');
    assert.equal((await engine.waitExit()).code, 0);
    const out = { engine_exit: 0 };

    const second = newEngine();
    const r = await second.rpc('engine.init', initParams(dir, launcher.endpoint, { connect_timeout_ms: 4000 }), 60_000);
    out.second_init = r.error ? r.error.data : 'connected';
    out.blocked_event = second.events('event.connection').find(e => e.state === 'blocked') || null;
    second.child.stdin.end();
    await second.waitExit();

    if (live.xtestAvailable()) {
      out.human_key_sent = live.humanKey(xvfb.display, 'Return');
      await live.sleep(1000);
    }
    engine = newEngine();
    const third = await engine.rpc('engine.init', initParams(dir, launcher.endpoint, { connect_timeout_ms: 15_000, allowed_tools: ['browser_snapshot'] }), 60_000);
    out.third_init = third.error ? third.error.data : 'connected';
    note('restart_with_open_dialog', out);
    assert.equal(out.second_init.reason, 'connect_blocked');
    assert.equal(out.blocked_event.targets[0].target_id, t);
    if (live.xtestAvailable()) assert.equal(out.third_init, 'connected');
  });

  test('pages whose process was killed do not stop the next engine, and no form is sent twice', async () => {
    const t = (await pageBy(p => p.url.startsWith(site.origin))).target_id;
    await evalIn(t, `document.body.innerHTML = '<form method=post action="/click"></form>'; setTimeout(() => document.forms[0].submit(), 0); 1`);
    await waitFor(() => site.requests.includes('POST /click') && pageBy(p => p.target_id === t && p.url === `${site.origin}/click`), 10_000, 'submitted form');
    const before = (await pages()).map(p => p.target_id).sort();
    await engine.call('engine.shutdown');
    assert.equal((await engine.waitExit()).code, 0);
    const renderers = await live.rawCdp(mods.utilsBundle, launcher.endpoint, async send =>
      (await send('SystemInfo.getProcessInfo')).processInfo.filter(p => p.type === 'renderer').map(p => p.id));
    assert.ok(renderers.length > 0);
    for (const pid of renderers) { try { process.kill(pid, 'SIGKILL'); } catch { /* already gone */ } }
    await live.sleep(1000);
    const seen = site.requests.length;
    engine = newEngine();
    const r = await engine.rpc('engine.init', initParams(dir, launcher.endpoint, { connect_timeout_ms: 15_000, allowed_tools: ['browser_snapshot'] }), 60_000);
    note('restart_with_crashed_pages', { init: r.error ? r.error.data : 'connected', killed: renderers.length,
      reopened: (engine.stderr.match(/had crashed: opened again/g) || []).length });
    assert.equal(r.error, undefined);
    assert.match(engine.stderr, /had crashed: opened again/);
    assert.deepEqual((await pages()).map(p => p.target_id).sort(), before, 'the same tabs');
    assert.equal(await evalIn(t, '1 + 1'), 2);
    assert.ok(site.requests.slice(seen).includes('GET /click'), 'the page came back');
    assert.deepEqual(site.requests.filter(q => q.startsWith('POST')), ['POST /click'], 'the form was sent once');
  });

  test('shutdown leaves the browser and its pages running, with nothing attached', async () => {
    if ((await engine.call('engine.status')).state !== 'connected') return;
    const before = (await pages()).map(p => p.target_id).sort();
    await engine.call('engine.shutdown');
    assert.equal((await engine.waitExit()).code, 0);
    assert.ok(live.alive(launcher.chromiumPid), 'Chromium still runs');
    const after = await live.rawCdp(mods.utilsBundle, launcher.endpoint, async send => {
      const { targetInfos } = await send('Target.getTargets');
      const { targetId } = await send('Target.createTarget', { url: `${site.origin}/?after-shutdown` });
      await live.sleep(1500);
      const created = (await send('Target.getTargets')).targetInfos.find(x => x.targetId === targetId);
      await send('Target.closeTarget', { targetId });
      return { pages: targetInfos.filter(x => x.type === 'page'), created };
    });
    note('after_shutdown', { pages: after.pages.map(p => ({ url: p.url, attached: p.attached })), new_tab_loaded: after.created.title });
    assert.deepEqual(after.pages.map(p => p.targetId).sort(), before);
    assert.ok(after.pages.every(p => !p.attached), 'no session left attached');
    assert.equal(after.created.title, 'home', 'a new tab still loads');
  });

  test('side effects: nothing in HOME or a temp folder, Playwright state only in cache_dir', async () => {
    const home = fs.readdirSync(path.join(dir, 'home'));
    const procTmp = fs.readdirSync(path.join(dir, 'proc-tmp'));
    const cacheTmp = fs.readdirSync(path.join(dir, 'cache', 'tmp'));
    // Informational only: other processes on the host share /tmp.
    const tmpNew = fs.readdirSync(os.tmpdir()).filter(n => !tmpBefore.has(n) && /^(playwright|pw-)/.test(n));
    note('side_effects', { home_entries: home, process_tmp_entries: procTmp, cache_tmp_entries: cacheTmp,
      cache_dir: fs.readdirSync(path.join(dir, 'cache')), host_tmp_new_playwright_entries_any_process: tmpNew });
    assert.deepEqual(home, []);
    assert.deepEqual(procTmp, []);
    assert.deepEqual(cacheTmp.filter(n => /^(playwright|pw-)/.test(n)), []);
    for (const e of procs) assert.notEqual(e.child.exitCode, null, 'every engine process exited');
    // The secret never reached any engine's output.
    for (const e of procs) assert.ok(!e.output().includes(SECRET), 'no secret in engine output');
  });
});

describe('LIVE restored tabs', { skip: !LIVE && 'live test: set CE_LIVE_TESTS=1' }, () => {
  test('a restored form result that Chromium has not loaded is loaded as it was, and nothing is sent', { timeout: 90_000 }, async () => {
    const dir = tmpdir('restore'), mods = modules(), profile = path.join(dir, 'profile');
    const xvfb = await live.startXvfb(path.join(dir, 'xvfb.log')), site = await fixtureSite.start();
    live.seedProfile(profile, path.join(dir, 'downloads'));
    const start = extra => live.startLauncher({ socket: path.join(dir, 'cdp.sock'), profileDir: profile, display: xvfb.display,
      logFile: path.join(dir, 'chromium.log'), modulesDir: modulesDir(), extra });
    const stop = l => { const gone = new Promise(r => l.proc.once('exit', r)); l.proc.kill('SIGTERM'); return gone; };
    let launcher = await start([]), engine;
    try {
      // More tabs than Chromium loads by itself after a restore; the one with the form result was used longest ago.
      await live.rawCdp(mods.utilsBundle, launcher.endpoint, async send => {
        const ids = [];
        for (let i = 0; i < 30; i++) ids.push((await send('Target.createTarget', { url: `${site.origin}/?tab${i}` })).targetId);
        await live.sleep(2000);
        const { sessionId } = await send('Target.attachToTarget', { targetId: ids[6], flatten: true });
        await send('Target.activateTarget', { targetId: ids[6] });
        await send('Runtime.evaluate', { expression: `document.body.innerHTML = '<form method=post action="/click"></form>'; document.forms[0].submit()` }, sessionId);
        await live.sleep(1000);
        for (const targetId of ids.slice(11)) { await send('Target.activateTarget', { targetId }); await live.sleep(150); }
        await live.sleep(3000);
      });
      await stop(launcher);
      launcher = await start(['--restore-last-session']);
      await live.sleep(9000);
      const sent = site.requests.length;
      engine = new EngineProcess();
      const r = await engine.rpc('engine.init', initParams(dir, launcher.endpoint, { connect_timeout_ms: 15_000, allowed_tools: ['browser_snapshot'] }), 60_000);
      assert.equal(r.error, undefined);
      assert.match(engine.stderr, /was restored but not loaded: loaded/, 'the run had unloaded tabs');
      assert.doesNotMatch(engine.stderr, /had crashed/);
      const page = (await engine.call('engine.status')).targets.find(p => p.url === `${site.origin}/click`);
      const { result } = await engine.call('cdp.send', { target: page.target_id, method: 'Page.getNavigationHistory' });
      assert.equal(result.entries.length, 2, 'no new history entry');
      assert.deepEqual(site.requests.filter(q => q.startsWith('POST')), ['POST /click']);
      assert.ok(!site.requests.slice(sent).some(q => q.endsWith('/click')), 'the shown result was not asked for again');
    } finally {
      if (engine) engine.kill();
      await stop(launcher); xvfb.proc.kill('SIGTERM'); await site.close();
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});
