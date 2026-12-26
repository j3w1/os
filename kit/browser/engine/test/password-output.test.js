'use strict';
// PoD#2, mocked: the real engine and embedded Playwright MCP against a fake CDP browser.
// Only the browser's JS/DOM replies are scripted; actual fills, MCP formatting, network/console
// bookkeeping, stdout scrubbing and output-file scrubbing run in the engine child unchanged.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { startWorld, until } = require('./support/harness');
const { GRACE_MS, MARK } = require('../lib/redact');

const PAGE = 'PAGE0000000000000000000000000001';
const OTHER = 'PAGE0000000000000000000000000002';
const ORIGIN = 'http://127.0.0.1:9';
const SECRET = 'PES186 synthetic"value\\ with é+!~';
const FORMS = [SECRET, JSON.stringify(SECRET).slice(1, -1), encodeURIComponent(SECRET),
  new URLSearchParams({ password: SECRET }).toString().slice('password='.length)];
const ECHO = FORMS.map((v, i) => `encoding-${i}:${v}`).join(' | ');

// Chromium's returnByValue protocol for Playwright's utility-script serializer.
function serialized(v) {
  if (v === null) return { v: 'null' };
  if (Array.isArray(v)) return { a: v.map(serialized) };
  if (v && typeof v === 'object') return { o: Object.entries(v).map(([k, v]) => ({ k, v: serialized(v) })) };
  return v;
}

function scriptPage(fake) {
  fake.hooks['Page.createIsolatedWorld'] = (p, { session, target }) => {
    const id = fake.nextId++;
    const context = { id, name: p.worldName || '', origin: ORIGIN, uniqueId: `world-${id}`,
      auxData: { frameId: p.frameId, isDefault: false } };
    fake.contexts.set(id, { sessionId: session.id, targetId: target.targetId, frameId: p.frameId, ...context });
    fake.emit(session.id, 'Runtime.executionContextCreated', { context });
    return { executionContextId: id };
  };
  fake.hooks['Runtime.evaluate'] = p => {
    if ((p.expression || '').includes('module.exports'))
      return { result: { type: 'object', objectId: 'playwright-injected' } };
  };
  fake.hooks['Runtime.callFunctionOn'] = p => {
    if (!p.functionDeclaration.includes('utilityScript.evaluate')) return;
    const args = JSON.stringify(p.arguments);
    let value = null;
    if (args.includes('ariaSnapshotJSON'))
      value = { json: [{ role: 'textbox', name: 'Password', ref: 'e1', text: ECHO }], iframeRefs: [], iframeDepths: {} };
    else if (args.includes('document.title')) value = 'fixture page';
    else if (args.includes('window.echoed')) value = { result: ECHO, isFunction: true };
    return { result: { type: typeof value, value: serialized(value) } };
  };
  fake.hooks['Network.getRequestPostData'] = () => ({ postData: ECHO });
}

function emitOutputs(fake, targetId, suffix) {
  const target = fake.targets.get(targetId);
  const frame = target.frames[0];
  for (const session of fake.sessionsFor(targetId)) {
    if (session.runtime) {
      const context = [...fake.contexts.values()].find(c => c.sessionId === session.id && c.auxData?.isDefault);
      if (context) fake.emit(session.id, 'Runtime.consoleAPICalled', {
        type: 'log', args: [{ type: 'string', value: ECHO }], executionContextId: context.id, timestamp: Date.now(),
        stackTrace: { callFrames: [] },
      });
    }
    if (!session.network) continue;
    const requestId = `echo-${suffix}`;
    fake.emit(session.id, 'Network.requestWillBeSent', {
      requestId, loaderId: frame.loaderId, documentURL: target.url, frameId: frame.id,
      type: 'Fetch', timestamp: 1, wallTime: 1, initiator: { type: 'script' },
      request: { url: `${ORIGIN}/echo?${ECHO}`, method: 'POST', headers: { 'X-Fixture': ECHO },
        hasPostData: true, postData: ECHO, postDataEntries: [{ bytes: Buffer.from(ECHO).toString('base64') }] },
    });
    fake.emit(session.id, 'Network.requestWillBeSentExtraInfo', {
      requestId, associatedCookies: [], headers: { 'X-Fixture': ECHO }, connectTiming: {},
    });
    fake.emit(session.id, 'Network.responseReceived', {
      requestId, loaderId: frame.loaderId, frameId: frame.id, type: 'Fetch', timestamp: 2, hasExtraInfo: false,
      response: { url: `${ORIGIN}/echo?${ECHO}`, status: 200, statusText: 'OK', headers: {}, mimeType: 'text/plain',
        protocol: 'http/1.1', remoteIPAddress: '127.0.0.1', remotePort: 9 },
    });
    fake.emit(session.id, 'Network.loadingFinished', { requestId, timestamp: 3, encodedDataLength: ECHO.length });
  }
}

function textOf(r) {
  assert.ok(!r.error, JSON.stringify(r));
  assert.ok(!r.result.isError, JSON.stringify(r));
  return r.result.content.filter(c => c.type === 'text').map(c => c.text).join('\n');
}

function masked(text, label) {
  assert.ok(text.includes(MARK), `${label} must carry masked content: ${text}`);
  for (const form of FORMS) assert.ok(!text.includes(form), `${label} leaked an encoding`);
  for (let i = 0; i < FORMS.length; i++) assert.ok(text.includes(`encoding-${i}:`), `${label} lost encoding-${i}`);
}

test('filled text stays masked in snapshot/evaluate/console/network across submit and navigation until close plus grace',
  { timeout: 60_000 }, async () => {
    const w = await startWorld({ pages: [{ targetId: PAGE, url: `${ORIGIN}/login`, title: 'login',
      frames: [{ id: PAGE, url: `${ORIGIN}/login`, securityOrigin: ORIGIN, loaderId: 'LOGIN' }],
      nodes: [{ backendNodeId: 11, frameId: PAGE, nodeName: 'INPUT', attributes: ['type', 'password'], state: { type: 'password' } }] }],
      before: ({ fake }) => scriptPage(fake), initExtra: { allowed_tools: [
        'browser_snapshot', 'browser_evaluate', 'browser_console_messages', 'browser_network_requests', 'browser_network_request', 'browser_tabs'],
      },
    });
    let id = 0;
    const mcp = (method, params) => w.engine.call('mcp.message', { session: 'agent',
      message: { jsonrpc: '2.0', id: ++id, method, params } });
    const tool = async (name, args = {}) => textOf((await mcp('tools/call', { name, arguments: args })).response);
    try {
      const opened = await w.engine.call('mcp.open', { session: 'agent' });
      await mcp('initialize', { protocolVersion: '2025-06-18', capabilities: {}, clientInfo: { name: 'fixture', version: '0' } });
      await w.engine.call('page.fill_secret', { target_id: PAGE, frame_id: PAGE, backend_node_id: 11,
        expected_origin: ORIGIN, loader_id: 'LOGIN', value: SECRET });
      assert.equal(w.fake.targets.get(PAGE).nodes.get(11).value, SECRET, 'the fake browser received the real fill');

      const readAll = async suffix => {
        emitOutputs(w.fake, PAGE, suffix);
        masked(await tool('browser_snapshot'), 'snapshot');
        const snapshotFile = path.join(opened.output_dir, `snapshot-${suffix}.yml`);
        await tool('browser_snapshot', { filename: snapshotFile });
        masked(fs.readFileSync(snapshotFile, 'utf8'), 'snapshot file in the scrubbed output folder');
        masked(await tool('browser_evaluate', { function: '() => window.echoed' }), 'evaluate');
        masked(await tool('browser_console_messages'), 'console');
        const requests = await tool('browser_network_requests', { static: true });
        masked(requests, 'network URL list');
        const index = /(?:^|\n)(\d+)\. \[POST\]/.exec(requests)?.[1];
        assert.ok(index, requests);
        for (const part of ['request-body', 'request-headers'])
          masked(await tool('browser_network_request', { index: Number(index), part }), part);
        const raw = await w.engine.call('cdp.send', { target: PAGE, method: 'Network.getRequestPostData', params: { requestId: `echo-${suffix}` } });
        masked(raw.result.postData, 'raw CDP');
      };
      await readAll('filled');
      await w.engine.call('page.submit', { target_id: PAGE, frame_id: PAGE, backend_node_id: 11,
        expected_origin: ORIGIN, loader_id: 'LOGIN' });
      assert.equal(w.fake.targets.get(PAGE).submitted.length, 1, 'one real submit');
      const page = w.fake.targets.get(PAGE);
      page.url = `${ORIGIN}/home`;
      page.frames[0] = { id: PAGE, url: page.url, securityOrigin: ORIGIN, loaderId: 'HOME' };
      const mark = w.engine.mark();
      for (const session of w.fake.sessionsFor(PAGE)) if (session.page)
        w.fake.emit(session.id, 'Page.frameNavigated', { frame: page.frames[0], type: 'Navigation' });
      await w.engine.waitEventAfter(mark, 'event.navigation', e => e.loader_id === 'HOME');
      await readAll('navigated');
      // R1: an outside filename is refused before any unmasked copy can be written.
      const namedFile = path.join(w.dir, 'out', 'caller-named.yml');
      await assert.rejects(tool('browser_snapshot', { filename: namedFile }),
        error => error.rpc.data.refusal === 'export_path');
      assert.equal(fs.existsSync(namedFile), false);
      // Remains held beyond a grace interval while this tab is open.
      await new Promise(r => setTimeout(r, GRACE_MS + 100));
      masked(await tool('browser_evaluate', { function: '() => window.echoed' }), 'still-open tab');
      w.fake.addTarget({ targetId: OTHER, url: `${ORIGIN}/other`, title: 'other' });
      await w.engine.waitEvent('event.target', e => e.target_id === OTHER && e.change === 'created');
      let tabs;
      await until(async () => (tabs = await tool('browser_tabs', { action: 'list' })).includes('/other'),
        5000, 'the other page is attached and listed by Playwright');
      const otherIndex = /(?:^|\n)- (\d+):[^\n]*\/other/.exec(tabs)?.[1];
      assert.ok(otherIndex, tabs);
      await tool('browser_tabs', { action: 'select', index: Number(otherIndex) });
      w.fake.removeTarget(PAGE);
      await w.engine.waitEvent('event.target', e => e.target_id === PAGE && e.change === 'destroyed');
      // A different tab is available for reads during and after the closed tab's grace.
      masked(await tool('browser_evaluate', { function: '() => window.echoed' }), 'closed tab grace');
      let released;
      await until(async () => !(released = await tool('browser_evaluate', { function: '() => window.echoed' })).includes(MARK),
        GRACE_MS + 3000, 'the hold releases only after close plus grace');
      assert.ok(released.includes(FORMS[1]), 'the original value returns JSON-escaped after the hold releases');
    } finally { await w.close(); }
  });
