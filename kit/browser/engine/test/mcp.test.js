'use strict';
// Mocked: embedded Playwright MCP sessions and the engine's tool filter.

const { describe, test, before, after } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { startWorld, tmpdir } = require('./support/harness');
const { McpSessions, toolAllowed, capabilitiesFor } = require('../lib/mcp');

const FORBIDDEN = ['browser_run_code_unsafe', 'browser_install', 'browser_close'];

async function handshake(engine, session, id = 1) {
  const init = await engine.call('mcp.message', { session, message: { jsonrpc: '2.0', id, method: 'initialize', params: { protocolVersion: '2025-06-18', capabilities: {}, clientInfo: { name: 'test', version: '0' } } } });
  await engine.call('mcp.message', { session, message: { jsonrpc: '2.0', method: 'notifications/initialized' } });
  return init.response;
}

async function toolNames(engine, session, id) {
  const r = await engine.call('mcp.message', { session, message: { jsonrpc: '2.0', id, method: 'tools/list' } });
  return r.response.result.tools.map(t => t.name).sort();
}

describe('tool filter', () => {
  test('forbidden tools are never allowed, whatever the list says', () => {
    for (const t of FORBIDDEN) {
      assert.equal(toolAllowed(t, new Set(['*'])), false);
      assert.equal(toolAllowed(t, new Set([t])), false);
    }
    assert.equal(toolAllowed('browser_click', new Set(['browser_click'])), true);
    assert.equal(toolAllowed('browser_click', new Set(['browser_snapshot'])), false);
    assert.equal(toolAllowed('browser_click', new Set(['*'])), true);
  });

  test('capabilities follow the allowed tools unless given', () => {
    const tools = [{ capability: 'core', schema: { name: 'browser_click' } }, { capability: 'vision', schema: { name: 'browser_mouse_click_xy' } }, { capability: 'pdf', schema: { name: 'browser_pdf_save' } }];
    assert.deepEqual(capabilitiesFor(new Set(['browser_click', 'browser_mouse_click_xy']), tools), ['vision']);
    assert.deepEqual(capabilitiesFor(new Set(['browser_click']), tools, ['pdf']), ['pdf']);
  });
});

describe('mcp sessions', () => {
  let w;
  before(async () => {
    w = await startWorld({ initExtra: { allowed_tools: ['browser_navigate', 'browser_snapshot', 'browser_click', 'browser_mouse_click_xy', ...FORBIDDEN] } });
  });
  after(async () => { await w.close(); });

  test('open, initialize, filtered tools/list', async () => {
    const opened = await w.engine.call('mcp.open', { session: 'agent-1' });
    assert.deepEqual(opened.tools_allowed.sort(), ['browser_click', 'browser_mouse_click_xy', 'browser_navigate', 'browser_snapshot']);
    assert.ok(opened.output_dir.startsWith(w.dir));
    const init = await handshake(w.engine, 'agent-1');
    assert.equal(init.result.serverInfo.version.startsWith('1.64'), true);
    // browser_mouse_click_xy needs the vision capability, which the engine derived.
    assert.deepEqual(await toolNames(w.engine, 'agent-1', 2), ['browser_click', 'browser_mouse_click_xy', 'browser_navigate', 'browser_snapshot']);
  });

  test('tools/call of a forbidden or unlisted tool is refused before the server sees it', async () => {
    for (const [i, name] of [...FORBIDDEN, 'browser_evaluate', 'browser_tabs'].entries()) {
      const r = await w.engine.call('mcp.message', { session: 'agent-1', message: { jsonrpc: '2.0', id: 100 + i, method: 'tools/call', params: { name, arguments: {} } } });
      assert.equal(r.response.id, 100 + i);
      assert.equal(r.response.error.code, -32602);
      assert.equal(r.response.error.data.refusal, 'tool_not_allowed');
    }
  });

  test('a narrower list per session, and session errors', async () => {
    await w.engine.call('mcp.open', { session: 'agent-2', allowed_tools: ['browser_snapshot', 'browser_evaluate', 'browser_close'] });
    await handshake(w.engine, 'agent-2');
    assert.deepEqual(await toolNames(w.engine, 'agent-2', 2), ['browser_snapshot']);
    assert.equal((await w.engine.rpc('mcp.open', { session: 'agent-2' })).error.data.refusal, 'session_exists');
    assert.equal((await w.engine.rpc('mcp.message', { session: 'nobody', message: { jsonrpc: '2.0', id: 1, method: 'tools/list' } })).error.data.refusal, 'unknown_session');
    assert.equal((await w.engine.rpc('mcp.message', { session: 'agent-2', message: [1] })).error.code, -32602);
    assert.deepEqual((await w.engine.call('engine.status')).mcp_sessions.sort(), ['agent-1', 'agent-2']);
    assert.deepEqual(await w.engine.call('mcp.close', { session: 'agent-2' }), { closed: true });
    assert.equal((await w.engine.rpc('mcp.close', { session: 'agent-2' })).error.data.refusal, 'unknown_session');
  });

  test('closing a session closes nothing in the browser', async () => {
    await w.engine.call('mcp.close', { session: 'agent-1' });
    assert.ok(w.fake.targets.has('PAGE0000000000000000000000000001'));
    assert.equal(w.fake.sent('Target.closeTarget').length, 0);
    assert.equal(w.fake.sent('Browser.close').length, 0);
  });
});

describe('#290 read and export', () => {
  test('#433 scrubs arbitrary text suffixes while preserving binary outputs', async () => {
    const redact = require('../lib/redact');
    const dir = tmpdir('text-suffixes');
    const release = redact.hold('synthetic-value-433');
    const mcp = { createConnection: async () => ({ connect: async transport => {
      transport.onmessage = async message => {
        const file = message.params.arguments.filename;
        fs.writeFileSync(file, file.endsWith('.png') ? Buffer.from([137, 80, 78, 71, 255]) : 'synthetic-value-433');
        await transport.send({ jsonrpc: '2.0', id: message.id, result: { content: [] } });
      };
    }, close: async () => {} }) };
    const sessions = new McpSessions({ mcp, getContext() {}, outputDir: dir, allowedTools: ['browser_snapshot'], notify() {}, diag() {} });
    try {
      const opened = await sessions.open({ session: 'suffixes' });
      let id = 1;
      for (const filename of ['page.html', 'data.csv', 'source.js', 'no-extension', 'UPPER.TXT', 'binary.png']) {
        await sessions.message({ session: 'suffixes', message: { jsonrpc: '2.0', id: id++, method: 'tools/call',
          params: { name: 'browser_snapshot', arguments: { filename } } } });
        const bytes = fs.readFileSync(path.join(opened.output_dir, filename));
        if (filename.endsWith('.png')) assert.deepEqual(bytes, Buffer.from([137, 80, 78, 71, 255]));
        else assert.equal(bytes.toString(), redact.MARK, filename);
      }
    } finally { release(); await sessions.closeAll(); fs.rmSync(dir, { recursive: true, force: true }); }
  });

  test('#433 sweeps crash leftovers once and clears only the withheld request export', async () => {
    const dir = tmpdir('export-lifetime');
    const stale = path.join(dir, '0123456789abcdef');
    fs.mkdirSync(stale);
    fs.writeFileSync(path.join(stale, 'private.json'), 'synthetic stale export');
    const unrelated = path.join(dir, 'keep.txt');
    fs.writeFileSync(unrelated, 'fixture');
    let finishOld;
    const mcp = { createConnection: async () => ({ connect: async transport => {
      transport.onmessage = async message => {
        if (message.id === 11) await new Promise(resolve => { finishOld = resolve; });
        fs.writeFileSync(message.params.arguments.filename, '{}');
        await transport.send({ jsonrpc: '2.0', id: message.id, result: { content: [] } });
      };
    }, close: async () => {} }) };
    const sessions = new McpSessions({ mcp, getContext() {}, outputDir: dir, allowedTools: ['browser_storage_state'], notify() {}, diag() {} });
    try {
      assert.equal(fs.existsSync(stale), false);
      assert.equal(fs.readFileSync(unrelated, 'utf8'), 'fixture');
      const opened = await sessions.open({ session: 'exports' });
      const call = (id, filename) => sessions.message({ session: 'exports', message: { jsonrpc: '2.0', id, method: 'tools/call',
        params: { name: 'browser_storage_state', arguments: { filename } } } });
      const old = call(11, 'old.json');
      await call(12, 'resumed.json');
      finishOld();
      await old;
      sessions.clearExports('exports', 11);
      assert.equal(fs.existsSync(path.join(opened.output_dir, 'old.json')), false);
      assert.equal(fs.existsSync(path.join(opened.output_dir, 'resumed.json')), true);
      await sessions.open({ session: 'other' });
      assert.equal(fs.existsSync(path.join(opened.output_dir, 'resumed.json')), true, 'opening a session never sweeps a live folder');
      await sessions.close({ session: 'exports' });
      assert.equal(fs.existsSync(path.join(opened.output_dir, 'resumed.json')), false);
    } finally { await sessions.closeAll(); fs.rmSync(dir, { recursive: true, force: true }); }
  });

  test('every output filename is confined before a tool can overwrite state or a staged manifest', async () => {
    const dir = tmpdir('output-policy');
    const names = ['browser_evaluate', 'browser_snapshot', 'browser_take_screenshot', 'browser_pdf_save',
      'browser_console_messages', 'browser_network_requests'];
    const mcp = { createConnection: async () => ({ connect: async transport => {
      transport.onmessage = async message => {
        fs.writeFileSync(message.params.arguments.filename, 'fixture-output');
        await transport.send({ jsonrpc: '2.0', id: message.id, result: { content: [] } });
      };
    }, close: async () => {} }) };
    const sessions = new McpSessions({ mcp, getContext() {}, outputDir: dir, allowedTools: names,
      notify() {}, diag() {} });
    try {
      const opened = await sessions.open({ session: 'guard' });
      const outside = path.join(dir, 'manifest.json');
      fs.writeFileSync(outside, 'fixture-manifest');
      let id = 1;
      const call = (name, filename) => sessions.message({ session: 'guard', message: { jsonrpc: '2.0', id: id++,
        method: 'tools/call', params: { name, arguments: { filename } } } });
      for (const name of names) {
        for (const filename of [outside, '../manifest.json', 'nested/manifest.json'])
          await assert.rejects(call(name, filename), error => error.data.refusal === 'export_path');
      }
      assert.equal(fs.readFileSync(outside, 'utf8'), 'fixture-manifest');
      await call('browser_snapshot', path.join(opened.output_dir, 'safe.yml'));
      assert.equal(fs.statSync(path.join(opened.output_dir, 'safe.yml')).mode & 0o777, 0o600);
    } finally { await sessions.closeAll(); fs.rmSync(dir, { recursive: true, force: true }); }
  });

  test('cookie reads return values; storage export is private, confined and never overwrites', async () => {
    const w = await startWorld({ pages: [], initExtra: { allowed_tools: ['browser_cookie_list', 'browser_storage_state'] } });
    try {
      const value = 'cookie-fixture-290';
      w.fake.hooks['Storage.getCookies'] = () => ({ cookies: [{ name: 'fixture', value, domain: 'fixture.test', path: '/', expires: -1, httpOnly: true, secure: true, sameSite: 'Lax' }] });
      const opened = await w.engine.call('mcp.open', { session: 'export-290' });
      await handshake(w.engine, 'export-290');
      let id = 10;
      const call = args => w.engine.rpc('mcp.message', { session: 'export-290', message: {
        jsonrpc: '2.0', id: id++, method: 'tools/call', params: args } });
      const read = await call({ name: 'browser_cookie_list', arguments: {} });
      assert.ok(JSON.stringify(read.result.response).includes(value));
      const exported = await call({ name: 'browser_storage_state', arguments: { filename: 'fixture.json' } });
      assert.equal(exported.result.response.result.isError, undefined);
      const file = path.join(opened.output_dir, 'fixture.json');
      assert.ok(fs.readFileSync(file, 'utf8').includes(value));
      assert.equal(fs.statSync(file).mode & 0o777, 0o600);
      assert.equal(fs.statSync(opened.output_dir).mode & 0o777, 0o700);
      assert.equal(JSON.stringify(exported).includes(value), false);
      const outside = path.join(w.dir, 'evidence.json');
      fs.writeFileSync(outside, 'fixture-untouched');
      fs.symlinkSync(outside, path.join(opened.output_dir, 'link.json'));
      for (const filename of ['../evidence.json', outside, 'nested/evidence.json', 'link.json', 'fixture.json']) {
        const rejected = await call({ name: 'browser_storage_state', arguments: { filename } });
        assert.equal(rejected.error.data.refusal, 'export_path');
      }
      assert.equal(fs.readFileSync(outside, 'utf8'), 'fixture-untouched');
      w.fake.hooks['Storage.getCookies'] = () => { throw new Error('fixture failure'); };
      const failed = await call({ name: 'browser_storage_state', arguments: { filename: 'failed.json' } });
      assert.ok(failed.result.response.result.isError);
      assert.equal(fs.existsSync(path.join(opened.output_dir, 'failed.json')), false);
      assert.equal(w.engine.stderr.includes(value), false);
      await w.engine.call('mcp.clear_exports', { session: 'export-290' });
      assert.equal(fs.existsSync(file), false);
      w.fake.hooks['Storage.getCookies'] = () => ({ cookies: [] });
      await call({ name: 'browser_storage_state', arguments: { filename: 'close.json' } });
      await w.engine.call('mcp.close', { session: 'export-290' });
      assert.equal(fs.existsSync(path.join(opened.output_dir, 'close.json')), false);
    } finally { await w.close(); }
  });

  test('the embedded MCP passes a plain file URL to Chromium after the controller path check', async () => {
    const w = await startWorld({ before: ({ fake }) => {
      // Stop at Chromium's navigation reply: this fake has no document renderer. Reaching this method
      // proves that MCP's own plain-file refusal is disabled, independently of controller dispatch.
      fake.hooks['Page.navigate'] = () => ({ errorText: 'fixture-navigation-stop' });
    } });
    try {
      const page = path.join(w.dir, 'fixture.html');
      fs.writeFileSync(page, '<title>Fixture</title>');
      await w.engine.call('mcp.open', { session: 'file-290' });
      await handshake(w.engine, 'file-290');
      const got = await w.engine.call('mcp.message', { session: 'file-290', message: {
        jsonrpc: '2.0', id: 10, method: 'tools/call', params: {
          name: 'browser_navigate', arguments: { url: 'file://' + page } } } });
      assert.ok(JSON.stringify(got).includes('fixture-navigation-stop'));
      assert.ok(w.fake.sent('Page.navigate').some(call => call.params.url === 'file://' + page));
    } finally { await w.close(); }
  });
});
