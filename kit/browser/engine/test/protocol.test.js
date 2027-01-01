'use strict';
// Mocked: the JSON-RPC protocol, engine lifecycle, and what reaches the (fake) browser.

const { describe, test, before, after } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { EngineProcess, startWorld, initParams, tmpdir, modules, until } = require('./support/harness');
const { FakeBrowser, DEFAULT_CONTEXT } = require('./support/fake-cdp');

const NEVER = ['Browser.close', 'Browser.crash', 'Browser.crashGpuProcess'];

describe('JSON-RPC framing', () => {
  // Started here, not while the file loads: a run that selects other tests never reaches after() to end it.
  let engine;
  before(() => { engine = new EngineProcess(); });
  after(async () => { engine.child.stdin.end(); await engine.waitExit().catch(() => engine.kill()); });

  test('malformed input gets standard errors, never an echo', async () => {
    engine.send('{not json');
    const parse = await engine.waitFor(m => m.error && m.error.code === -32700);
    assert.equal(parse.id, null);
    engine.send(JSON.stringify({ id: 7, method: 'engine.status' }));
    assert.equal((await engine.waitFor(m => m.id === 7)).error.code, -32600);
    engine.send(JSON.stringify({ jsonrpc: '2.0', id: 8, method: 'engine.status', params: [1] }));
    assert.equal((await engine.waitFor(m => m.id === 8)).error.code, -32600);
    const unknown = await engine.rpc('no.such.method', {});
    assert.equal(unknown.error.code, -32601);
  });

  test('before engine.init only status, init and shutdown work', async () => {
    assert.deepEqual(await engine.call('engine.status'), { state: 'idle', engine_version: '0.1.0' });
    for (const m of ['mcp.open', 'cdp.send', 'ext.list', 'downloads.list', 'page.observe', 'page.fill_secret', 'page.dialogs']) {
      const r = await engine.rpc(m, { session: 'x', target: 'browser', method: 'Browser.getVersion' });
      assert.equal(r.error.code, -32000, m);
      assert.equal(r.error.data.state, 'idle');
    }
  });

  test('engine.init validates its parameters', async () => {
    const bad = [
      {},
      { endpoint: 'http://x', downloads_dir: '/a', output_dir: '/b', cache_dir: '/c', allowed_tools: [] },
      { endpoint: 'ws+unix:///s:/devtools/browser', downloads_dir: 'rel', output_dir: '/b', cache_dir: '/c', allowed_tools: [] },
      { endpoint: 'ws+unix:///s:/devtools/browser', downloads_dir: '/a', output_dir: '/b', cache_dir: '/c', allowed_tools: 'all' },
    ];
    for (const p of bad) assert.equal((await engine.rpc('engine.init', p)).error.code, -32602);
  });
});

describe('lifecycle against a fake pipe browser', () => {
  test('init attaches, reports versions and arms download events via a temporary context', async () => {
    const w = await startWorld();
    try {
      assert.equal(w.initResult.browser_version, '154.0.8037.97');
      assert.equal(w.initResult.protocol_version, '1.3');
      assert.match(w.initResult.playwright_core, /^1\.64\./);
      const behaviors = w.fake.sent('Browser.setDownloadBehavior').map(m => m.params);
      assert.ok(behaviors.length >= 1);
      for (const b of behaviors) {
        assert.equal(b.behavior, 'deny');
        assert.ok(b.browserContextId && b.browserContextId !== DEFAULT_CONTEXT, 'never touches the default context');
      }
      assert.ok(behaviors.some(b => b.eventsEnabled === true));
      const disposed = w.fake.sent('Target.disposeBrowserContext').map(m => m.params.browserContextId);
      assert.ok(disposed.includes(behaviors[0].browserContextId), 'temporary context is disposed after arming');
      assert.ok(!disposed.includes(DEFAULT_CONTEXT), 'default context is never disposed');
      const st = await w.engine.call('engine.status');
      assert.equal(st.state, 'connected');
      assert.deepEqual(st.targets, [{ target_id: 'PAGE0000000000000000000000000001', type: 'page', url: 'http://127.0.0.1:9/', title: 'home' }]);
      assert.equal((await w.engine.rpc('engine.init', initParams(w.dir, w.endpoint))).error.data.refusal, 'already_initialized');
      // Playwright's artifacts and caches go where the controller said.
      for (const d of ['artifacts', 'xdg', 'tmp']) assert.ok(fs.existsSync(path.join(w.dir, 'cache', d)), d);
    } finally { await w.close(); }
  });

  test('shutdown disconnects only and leaves nothing attached on the pipe', async () => {
    const w = await startWorld();
    await w.engine.call('cdp.send', { target: 'browser', method: 'Browser.getVersion' });
    await w.engine.call('cdp.send', { target: 'PAGE0000000000000000000000000001', method: 'Runtime.evaluate', params: { expression: '1' }, keep: true });
    assert.deepEqual(await w.engine.call('engine.shutdown'), { ok: true });
    assert.equal((await w.engine.waitExit()).code, 0);
    for (const m of NEVER) assert.equal(w.fake.sent(m).length, 0, m);
    for (const m of w.fake.sent('Target.disposeBrowserContext')) {
      assert.ok(m.params.browserContextId && m.params.browserContextId !== DEFAULT_CONTEXT, 'default context is never disposed');
    }
    assert.equal(w.fake.sessions.size, 0, 'every session the engine or Playwright opened is detached');
    assert.equal(w.fake.root.autoAttach, null, 'root auto-attach is off');
    assert.ok(w.fake.targets.has('PAGE0000000000000000000000000001'), 'the page is still there');
    for (const m of w.fake.sent('Browser.setDownloadBehavior')) {
      assert.ok(m.params.browserContextId && m.params.browserContextId !== DEFAULT_CONTEXT, 'shutdown never touches the default context');
    }
    await w.close();
  });

  test('init fails loudly and disposes the temporary context if download-event arming fails', async () => {
    const dir = tmpdir('armfail');
    const fake = new FakeBrowser({ utilsBundle: modules().utilsBundle });
    fake.hooks['Browser.setDownloadBehavior'] = () => { throw new Error('download events unsupported'); };
    const endpoint = await fake.start(path.join(dir, 'cdp.sock'));
    const engine = new EngineProcess();
    try {
      const reply = await engine.rpc('engine.init', initParams(dir, endpoint));
      assert.ok(reply.error, 'init must fail loudly instead of silently losing download events');
      const created = fake.sent('Target.createBrowserContext');
      const disposed = fake.sent('Target.disposeBrowserContext');
      assert.equal(created.length, 1);
      assert.equal(disposed.length, 1);
      assert.ok(disposed[0].params.browserContextId && disposed[0].params.browserContextId !== DEFAULT_CONTEXT);
    } finally {
      engine.child.stdin.end();
      await engine.waitExit().catch(() => engine.kill());
      await fake.stop();
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  test('closing stdin (controller gone) also only disconnects', async () => {
    const w = await startWorld();
    w.engine.child.stdin.end();
    assert.equal((await w.engine.waitExit()).code, 0);
    for (const m of NEVER) assert.equal(w.fake.sent(m).length, 0, m);
    assert.equal(w.fake.sessions.size, 0);
    await w.close();
  });

  test('losing the CDP connection emits event.connection and exits 3', async () => {
    const w = await startWorld();
    w.fake.dropClient();
    const ev = await w.engine.waitEvent('event.connection', p => p.state === 'disconnected');
    assert.equal(ev.params.reason, 'cdp_connection_lost');
    assert.equal((await w.engine.waitExit()).code, 3);
    await w.close();
  });

  test('a restart over the same pipe still sees the pages a crashed engine left attached', async () => {
    const w = await startWorld();
    w.engine.kill();
    await w.engine.waitExit();
    // The fake pipe kept the dead engine's root auto-attach and sessions, as Chromium does.
    assert.ok(w.fake.root.autoAttach);
    assert.ok(w.fake.sessions.size > 0);
    const again = new EngineProcess();
    try {
      const r = await again.call('engine.init', initParams(w.dir, w.endpoint));
      assert.ok(r.preflight.detached_sessions >= 2, 'the dead engine\'s browser sessions were detached');
      assert.ok(w.fake.sent('Target.setAutoAttach').some(m => m.sessionId === '' && m.params.autoAttach === false), 'root auto-attach was reset');
      const st = await again.call('engine.status');
      assert.equal(st.targets.length, 1);
      // Playwright saw the page again (its root auto-attach was reset first).
      const observed = await again.call('page.observe', { target_id: 'PAGE0000000000000000000000000001' });
      assert.equal(observed.origin, 'http://127.0.0.1:9');
    } finally {
      await again.call('engine.shutdown');
      await again.waitExit();
      await w.close();
    }
  });

  test('a page whose renderer does not answer is reported and blocks the attach', async () => {
    const w = await startWorld({ init: false, pages: [
      { targetId: 'PAGE0000000000000000000000000001', url: 'http://127.0.0.1:9/', title: 'home' },
      { targetId: 'PAGE0000000000000000000000000002', url: 'http://127.0.0.1:9/dialog', title: 'stuck', blocked: true },
    ] });
    try {
      const r = await w.engine.rpc('engine.init', initParams(w.dir, w.endpoint, { connect_timeout_ms: 2500 }), 30_000);
      const blocked = w.engine.events('event.connection').find(e => e.state === 'blocked');
      assert.deepEqual(blocked.targets.map(t => t.target_id), ['PAGE0000000000000000000000000002']);
      assert.equal(r.error.data.reason, 'connect_blocked');
      assert.equal((await w.engine.call('engine.status')).state, 'idle');
    } finally { await w.close(); }
  });

  test('a crashed page is opened again once per connect; a page with a dialog is left alone', async () => {
    const id = n => 'PAGE000000000000000000000000000' + n;
    const pages = more => [
      { targetId: id(1), url: 'http://127.0.0.1:9/', title: 'home' },
      { targetId: id(2), url: 'https://ads.example/pay?secret=1', title: 'gone', crashed: true, ...more },
    ];
    const sent = w => w.fake.log.filter(m => /^Page\.(navigate|reload|navigateToHistoryEntry)$/.test(m.method)
      ).map(m => [m.method, m.params.url || m.params.entryId]);

    let w = await startWorld({ init: false, pages: pages() });
    try {
      const r = await w.engine.rpc('engine.init', initParams(w.dir, w.endpoint, { connect_timeout_ms: 5000 }), 30_000);
      assert.equal(r.error, undefined);
      assert.deepEqual(r.result.preflight.unresponsive, []);
      assert.deepEqual(sent(w), [['Page.navigateToHistoryEntry', 5], ['Page.navigate', 'https://ads.example/pay?secret=1']], 'one GET, never a reload');
      assert.match(w.engine.stderr, /page on ads\.example had crashed: opened again/);
      assert.doesNotMatch(w.engine.stderr, /secret|gone|\/pay/);
    } finally { await w.close(); }

    // A tab that session restore has not loaded is reported crashed too, but it still holds its page.
    w = await startWorld({ init: false, pages: pages({ crashed: 'unloaded' }) });
    try {
      const r = await w.engine.rpc('engine.init', initParams(w.dir, w.endpoint, { connect_timeout_ms: 5000 }), 30_000);
      assert.equal(r.error, undefined);
      assert.deepEqual(sent(w), [['Page.navigateToHistoryEntry', 5]], 'its address is never opened anew');
      assert.match(w.engine.stderr, /page on ads\.example was restored but not loaded: loaded/);
    } finally { await w.close(); }

    // History does not answer: nothing is known about the page, so nothing is opened.
    w = await startWorld({ init: false, pages: pages({ crashed: 'silent' }) });
    try {
      const r = await w.engine.rpc('engine.init', initParams(w.dir, w.endpoint, { connect_timeout_ms: 1500 }), 30_000);
      assert.equal(r.error.data.reason, 'connect_blocked');
      assert.deepEqual(sent(w), []);
    } finally { await w.close(); }

    w = await startWorld({ init: false, pages: [...pages({ crashesAgain: true }),
      { targetId: id(3), url: 'https://form.example/x', title: 'typing', blocked: true }] });
    try {
      const r = await w.engine.rpc('engine.init', initParams(w.dir, w.endpoint, { connect_timeout_ms: 1500 }), 40_000);
      assert.equal(r.error.data.reason, 'connect_blocked');
      assert.deepEqual(r.error.data.unresponsive.map(t => t.target_id).sort(), [id(2), id(3)]);
      assert.deepEqual(sent(w), [['Page.navigateToHistoryEntry', 5], ['Page.navigate', 'https://ads.example/pay?secret=1']], 'one try; the dialog page is never navigated');
      assert.match(w.engine.stderr, /page on form\.example blocks the attach: not answering/);
      assert.match(w.engine.stderr, /page on ads\.example blocks the attach: crashed/);
    } finally { await w.close(); }
  });

  test('event.target and event.navigation follow the browser', async () => {
    const w = await startWorld();
    try {
      w.fake.addTarget({ targetId: 'PAGE0000000000000000000000000003', url: 'http://127.0.0.1:9/new', title: 'new' });
      const created = await w.engine.waitEvent('event.target', p => p.change === 'created' && p.target_id === 'PAGE0000000000000000000000000003');
      assert.equal(created.params.type, 'page');
      // The engine's navigation watcher: a session under the engine's control session (not
      // Playwright's root-level one) that enabled the Page domain.
      const isWatcher = m => {
        const s = w.fake.sessions.get(m.sessionId);
        return m.method === 'Page.enable' && s && s.targetId === 'PAGE0000000000000000000000000003' && s.parent !== w.fake.root;
      };
      await until(() => w.fake.log.some(isWatcher), 5000, 'navigation watcher');
      for (const s of w.fake.sessionsFor('PAGE0000000000000000000000000003'))
        w.fake.emit(s.id, 'Page.frameNavigated', { frame: { id: 'PAGE0000000000000000000000000003', loaderId: 'L-NEW', url: 'http://127.0.0.1:9/next', securityOrigin: 'http://127.0.0.1:9', mimeType: 'text/html' }, type: 'Navigation' });
      const nav = await w.engine.waitEvent('event.navigation', p => p.target_id === 'PAGE0000000000000000000000000003');
      assert.deepEqual(nav.params, { target_id: 'PAGE0000000000000000000000000003', frame_id: 'PAGE0000000000000000000000000003', url: 'http://127.0.0.1:9/next', loader_id: 'L-NEW' });
      w.fake.removeTarget('PAGE0000000000000000000000000003');
      await w.engine.waitEvent('event.target', p => p.change === 'destroyed' && p.target_id === 'PAGE0000000000000000000000000003');
    } finally { await w.close(); }
  });
});

describe('dialogs stay open until someone handles them', () => {
  test('alert: reported, not dismissed, handled on request', async () => {
    const w = await startWorld();
    try {
      w.fake.openDialog('PAGE0000000000000000000000000001', 'alert', 'hello there');
      const ev = await w.engine.waitEvent('event.dialog', p => p.state === 'opened');
      assert.deepEqual({ ...ev.params, opened_at: undefined }, { target_id: 'PAGE0000000000000000000000000001', type: 'alert', state: 'opened', opened_at: undefined });
      assert.ok(!('message' in ev.params) && !('message_length' in ev.params));
      await new Promise(r => setTimeout(r, 800));
      assert.equal(w.fake.sent('Page.handleJavaScriptDialog').length, 0, 'Playwright did not auto-dismiss');
      assert.equal((await w.engine.call('page.dialogs')).dialogs.length, 1);
      const h = await w.engine.call('page.handle_dialog', { target_id: 'PAGE0000000000000000000000000001', accept: true });
      assert.deepEqual(h, { handled: true, type: 'alert', accepted: true });
      assert.equal(w.fake.sent('Page.handleJavaScriptDialog').length, 1);
      await w.engine.waitEvent('event.dialog', p => p.state === 'closed');
    } finally { await w.close(); }
  });

  test('prompt: only the message length is reported', async () => {
    const w = await startWorld();
    try {
      w.fake.openDialog('PAGE0000000000000000000000000001', 'prompt', 'Type the word', 'default');
      const ev = await w.engine.waitEvent('event.dialog', p => p.state === 'opened');
      assert.equal(ev.params.type, 'prompt');
      assert.equal(ev.params.message_length, 'Type the word'.length);
      assert.ok(!w.engine.stdout.includes('Type the word'));
      await w.engine.call('page.handle_dialog', { target_id: 'PAGE0000000000000000000000000001', accept: true, prompt_text: 'answer' });
      assert.equal(w.fake.sent('Page.handleJavaScriptDialog').pop().params.promptText, 'answer');
      assert.equal((await w.engine.rpc('page.handle_dialog', { target_id: 'PAGE0000000000000000000000000001', accept: false })).error.data.refusal, 'no_dialog');
    } finally { await w.close(); }
  });
});

describe('modules', () => {
  test('the engine refuses to start without its dependencies', async () => {
    const dir = tmpdir('nomods');
    const fake = new FakeBrowser({ utilsBundle: modules().utilsBundle });
    const endpoint = await fake.start(path.join(dir, 'cdp.sock'));
    const { spawn } = require('node:child_process');
    const child = spawn(process.execPath, [path.join(__dirname, '..', 'engine.js'), '--modules', dir], { stdio: ['pipe', 'pipe', 'pipe'] });
    let out = '';
    child.stdout.on('data', d => { out += d; });
    child.stdin.write(JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'engine.init', params: initParams(dir, endpoint) }) + '\n');
    await new Promise(r => { const t = setInterval(() => { if (out.includes('\n')) { clearInterval(t); r(); } }, 50); });
    const reply = JSON.parse(out.split('\n')[0]);
    assert.equal(reply.error.data.reason, 'modules_missing');
    assert.equal(reply.error.data.mismatch, undefined, 'missing, not of another version');
    child.stdin.end();
    await new Promise(r => child.on('exit', r));
    assert.equal(fake.connections, 0, 'nothing connected');
    await fake.stop();
    fs.rmSync(dir, { recursive: true, force: true });
  });
});

module.exports = { DEFAULT_CONTEXT };
