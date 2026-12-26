'use strict';
// Mocked: extension development calls and service-worker log capture from the first instruction.

const { describe, test, before, after } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { startWorld, until } = require('./support/harness');

const PAGE = 'PAGE0000000000000000000000000001';
const TAB = 'TAB00000000000000000000000000001';
const EXT = 'abcdefghijklmnopabcdefghijklmnop';

describe('extensions', () => {
  let w;
  let extDir;
  before(async () => {
    w = await startWorld({ pages: [
      { targetId: PAGE, url: 'http://127.0.0.1:9/', title: 'home' },
      { targetId: TAB, type: 'tab', url: 'http://127.0.0.1:9/', title: 'home', pageTargetId: PAGE },
    ] });
    extDir = path.join(w.dir, 'ext');
    fs.mkdirSync(extDir);
    fs.writeFileSync(path.join(extDir, 'manifest.json'), '{"manifest_version":3,"name":"x","version":"1.0.0"}');
  });
  after(async () => { await w.close(); });

  test('load, list, reload by id, uninstall', async () => {
    assert.equal((await w.engine.rpc('ext.load', { path: 'relative/ext' })).error.code, -32602);
    assert.equal((await w.engine.rpc('ext.load', { path: w.dir })).error.data.refusal, 'no_manifest');
    const { id } = await w.engine.call('ext.load', { path: extDir });
    assert.match(id, /^[a-p]{32}$/);
    assert.deepEqual((await w.engine.call('ext.list')).extensions, [{ id, name: 'Fake extension', version: '1.0.0', path: extDir, enabled: true }]);
    const loads = w.fake.sent('Extensions.loadUnpacked').length;
    assert.deepEqual(await w.engine.call('ext.reload', { id }), { id });
    assert.equal(w.fake.sent('Extensions.loadUnpacked').length, loads + 1);
    assert.equal(w.fake.sent('Extensions.loadUnpacked').pop().params.path, extDir);
    assert.equal((await w.engine.rpc('ext.reload', { id: EXT })).error.data.refusal, 'not_loaded');
    assert.deepEqual(await w.engine.call('ext.uninstall', { id }), { uninstalled: true });
    assert.deepEqual((await w.engine.call('ext.list')).extensions, []);
  });

  test('trigger_action needs a tab target and finds it for a page', async () => {
    assert.deepEqual(await w.engine.call('ext.trigger_action', { id: EXT, tab_target_id: TAB }), { triggered: true, tab_target_id: TAB });
    const before = new Set(w.fake.sessions.keys());
    assert.deepEqual(await w.engine.call('ext.trigger_action', { id: EXT, tab_target_id: PAGE }), { triggered: true, tab_target_id: TAB });
    assert.equal(w.fake.sent('Extensions.triggerAction').pop().params.targetId, TAB);
    assert.deepEqual([...w.fake.sessions.keys()].filter(id => !before.has(id)), [], 'tab lookup sessions were detached');
    assert.equal((await w.engine.rpc('ext.trigger_action', { id: EXT, tab_target_id: 'GONE' })).error.data.refusal, 'target_gone');
  });

  test('service-worker logs from its first instruction, bounded per extension', async () => {
    // The fake worker "runs" only when a debugger lets it: then it logs, errors and throws.
    w.fake.after = (msg, session) => {
      if (msg.method !== 'Runtime.runIfWaitingForDebugger') return;
      const t = w.fake.targets.get(session.targetId);
      if (!t || t.type !== 'service_worker') return;
      const enabled = w.fake.log.some(m => m.sessionId === session.id && m.method === 'Runtime.enable');
      if (!enabled) return;   // nobody listening on this session
      w.fake.emit(session.id, 'Runtime.consoleAPICalled', { type: 'log', args: [{ type: 'string', value: 'sw started v1' }], executionContextId: 1, timestamp: 1, stackTrace: { callFrames: [{ url: t.url, lineNumber: 0, columnNumber: 8, functionName: '' }] } });
      w.fake.emit(session.id, 'Runtime.consoleAPICalled', { type: 'error', args: [{ type: 'string', value: 'deliberate error' }, { type: 'number', value: 1 }], executionContextId: 1, timestamp: 2 });
      w.fake.emit(session.id, 'Runtime.exceptionThrown', { timestamp: 3, exceptionDetails: { exceptionId: 1, text: 'Uncaught', lineNumber: 3, columnNumber: 1, url: t.url, exception: { type: 'object', description: 'Error: thrown at start' } } });
    };
    w.fake.addTarget({ targetId: 'SW000000000000000000000000000001', type: 'service_worker', url: `chrome-extension://${EXT}/sw.js` });
    w.fake.addTarget({ targetId: 'SW000000000000000000000000000002', type: 'service_worker', url: 'https://site.test/sw.js' });
    await until(async () => (await w.engine.call('ext.sw_logs', { id: EXT })).entries.length >= 4, 5000, 'logs captured');
    const logs = await w.engine.call('ext.sw_logs', { id: EXT });
    assert.deepEqual(logs.entries.map(e => [e.kind, e.level, e.text]), [
      ['lifecycle', 'info', 'service worker attached before its first instruction'],
      ['console', 'log', 'sw started v1'],
      ['console', 'error', 'deliberate error 1'],
      ['exception', 'error', 'Error: thrown at start'],
    ]);
    assert.deepEqual(logs.running_workers, ['SW000000000000000000000000000001']);
    // Runtime.enable went out before the worker was released.
    const engineSw = w.fake.sessionsFor('SW000000000000000000000000000001').find(s => s.parent !== w.fake.root);
    const order = w.fake.log.filter(m => m.sessionId === engineSw.id).map(m => m.method);
    assert.ok(order.indexOf('Runtime.enable') < order.indexOf('Runtime.runIfWaitingForDebugger'), order.join(','));
    // since: only newer entries.
    const later = await w.engine.call('ext.sw_logs', { id: EXT, since: logs.entries[1].seq });
    assert.equal(later.entries.length, 2);
    // A website's worker is released and left alone.
    await until(() => w.fake.sessionsFor('SW000000000000000000000000000002').every(s => s.parent === w.fake.root), 3000, 'site worker released');
    assert.deepEqual((await w.engine.call('ext.sw_logs', { id: 'unknownextensionidaaaaaaaaaaaaaa' })).entries, []);
    w.fake.removeTarget('SW000000000000000000000000000001');
    await until(async () => (await w.engine.call('ext.sw_logs', { id: EXT })).running_workers.length === 0, 3000, 'worker gone');
    assert.equal((await w.engine.call('ext.sw_logs', { id: EXT })).entries.pop().text, 'service worker stopped or detached');
  });
});
