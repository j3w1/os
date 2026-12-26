'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const N = require('../lib/native.js');

// A fake chrome.runtime.Port and a manual clock.
function harness(opts) {
  const ports = [];
  const clock = { now: 0, timers: new Map(), next: 1 };
  const timers = {
    setTimeout(fn, ms) { const id = clock.next++; clock.timers.set(id, { at: clock.now + ms, fn }); return id; },
    clearTimeout(id) { clock.timers.delete(id); },
  };
  const advance = (ms) => {
    clock.now += ms;
    for (const [id, t] of [...clock.timers].sort((a, b) => a[1].at - b[1].at)) {
      if (t.at <= clock.now && clock.timers.has(id)) {
        clock.timers.delete(id);
        t.fn();
      }
    }
  };
  const connect = () => {
    if (opts && opts.fail) throw new Error('no host');
    const listeners = { message: [], disconnect: [] };
    const port = {
      sent: [], disconnected: false,
      onMessage: { addListener: (f) => listeners.message.push(f) },
      onDisconnect: { addListener: (f) => listeners.disconnect.push(f) },
      postMessage(m) { if (port.disconnected) throw new Error('disconnected'); port.sent.push(m); },
      disconnect() { port.disconnected = true; },
      reply(m) { listeners.message.forEach((f) => f(m)); },
      drop() { port.disconnected = true; listeners.disconnect.forEach((f) => f()); },
    };
    ports.push(port);
    return port;
  };
  const client = N.createClient({ connect, idleMs: 15000, timeoutMs: 130000, timers });
  return { client, ports, advance };
}

const tick = () => new Promise((r) => setImmediate(r));

test('a request opens the port, carries an id, and the reply comes back without it', async () => {
  const h = harness();
  assert.equal(h.client.open, false);
  const p = h.client.request('native.hello', { extension_version: '1.0.0' });
  assert.equal(h.ports.length, 1);
  assert.deepEqual(h.ports[0].sent, [{ extension_version: '1.0.0', id: 1, op: 'native.hello' }]);
  h.ports[0].reply({ id: 1, ok: true, controller_version: '1', owner_has_control: true });
  assert.deepEqual(await p, { ok: true, controller_version: '1', owner_has_control: true });
});

test('a request cannot choose its own id or op', async () => {
  const h = harness();
  h.client.request('native.hello', { id: 99, op: 'native.credential', extension_version: '1.0.0' });
  assert.equal(h.ports[0].sent[0].id, 1);
  assert.equal(h.ports[0].sent[0].op, 'native.hello');
});

test('replies are matched by id, in any order; unknown ids are ignored', async () => {
  const h = harness();
  const a = h.client.request('native.hello', {});
  const b = h.client.request('native.dismiss', { offer_id: 'x' });
  h.ports[0].reply({ id: 77, ok: true });
  h.ports[0].reply({ id: 2, ok: true });
  h.ports[0].reply({ id: 1, ok: false, code: 'unavailable' });
  assert.deepEqual(await b, { ok: true });
  assert.deepEqual(await a, { ok: false, code: 'unavailable' });
});

test('the port closes after the idle time, and only when nothing is pending or held', async () => {
  const h = harness();
  const p = h.client.request('native.hello', {});
  h.advance(20000);
  assert.equal(h.ports[0].disconnected, false, 'pending keeps it open');
  h.ports[0].reply({ id: 1, ok: true });
  await p;
  h.advance(14999);
  assert.equal(h.ports[0].disconnected, false);
  h.advance(1);
  assert.equal(h.ports[0].disconnected, true);
  assert.equal(h.client.open, false);
});

test('a hold keeps the port (and the worker) until released', () => {
  const h = harness();
  h.client.hold();
  assert.equal(h.ports.length, 1);
  h.advance(60000);
  assert.equal(h.ports[0].disconnected, false);
  h.client.release();
  h.advance(15000);
  assert.equal(h.ports[0].disconnected, true);
});

test('a dropped port answers everything pending as unavailable', async () => {
  const h = harness();
  const a = h.client.request('native.hello', { extension_version: '1.0.0' });
  const s = h.client.request('native.login_result', { offer_id: 'o', outcome: 'success', signal: 'navigated' });
  h.ports[0].drop();
  assert.equal((await a).code, 'unavailable');
  assert.deepEqual([(await s).code, (await s).outcome], ['unavailable', undefined]);
  const again = h.client.request('native.hello', {});
  assert.equal(h.ports.length, 2, 'the next request opens a new port');
  h.ports[1].reply({ id: 3, ok: true });
  assert.deepEqual(await again, { ok: true });
});

test('a request that never gets an answer times out as unavailable', async () => {
  const h = harness();
  const p = h.client.request('native.hello', {});
  h.advance(130000);
  assert.equal((await p).code, 'unavailable');
});

test('no host at all is unavailable, not a crash', async () => {
  const h = harness({ fail: true });
  assert.equal((await h.client.request('native.hello', {})).code, 'unavailable');
});

test('a port that throws on post answers unavailable', async () => {
  const h = harness();
  h.client.hold();
  h.ports[0].disconnected = true;
  assert.equal((await h.client.request('native.hello', {})).code, 'unavailable');
  await tick();
});

// ---------- no value reaches the extension (the owner's redesign) ----------

test('the client has nothing that asks for a value', () => {
  assert.deepEqual(Object.keys(N).sort(), ['createClient']);
  const sources = ['background.js', 'content.js', 'lib/common.js', 'lib/native.js', 'lib/offers.js']
    .map((f) => fs.readFileSync(path.join(__dirname, '..', f), 'utf8')).join('\n');
  for (const op of ['native.credential', 'native.accounts', 'native.save_confirm', 'native.fill_open', 'native.fill_close']) {
    assert.ok(!sources.includes(op), op);
  }
});
