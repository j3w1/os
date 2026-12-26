'use strict';
// The service worker's sender check as Chrome runs it (DELTA2B-9): background.js in a context of its own, with a fake
// chrome API and its own libraries, and its message listener asked by senders of every kind. Only a content script of
// an http(s) frame of this extension is answered; an extension page or worker, another extension, a frame of another
// scheme and an unknown message type are not.

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const ROOT = path.join(__dirname, '..');
const ID = 'mknacpmbegbabgjfeficomijcpacbidb';

function worker() {
  let listener = null;
  const event = () => ({ addListener() {}, removeListener() {} });
  const chrome = {
    runtime: {
      id: ID, lastError: undefined,
      onMessage: { addListener: (f) => { listener = f; } },
      connectNative: () => ({ onMessage: event(), onDisconnect: event(), postMessage() {}, disconnect() {} }),
    },
    storage: { session: { get: async () => ({}), set: async () => {} } },
    action: { setBadgeText: async () => {}, setBadgeBackgroundColor: async () => {}, setTitle: async () => {} },
    tabs: { onRemoved: event(), sendMessage: async () => {} },
    webNavigation: { onCommitted: event(), onHistoryStateUpdated: event(), getFrame: async () => null },
  };
  const context = vm.createContext({ chrome, setTimeout, clearTimeout, crypto: globalThis.crypto, URL });
  context.importScripts = (...files) => {
    for (const f of files) vm.runInContext(fs.readFileSync(path.join(ROOT, f), 'utf8'), context, { filename: f });
  };
  vm.runInContext(fs.readFileSync(path.join(ROOT, 'background.js'), 'utf8'), context, { filename: 'background.js' });
  assert.equal(typeof listener, 'function', 'the worker listens for messages');
  return listener;
}

test('only a content script of an http(s) frame of this extension is answered (DELTA2B-9)', async () => {
  const listen = worker();
  const page = { id: ID, tab: { id: 7 }, frameId: 0, origin: 'https://site.test', documentId: 'D1' };
  const message = { type: 'username_step', username: 'someone' };
  const reply = await new Promise((resolve) => assert.equal(listen(message, page, resolve), true));
  assert.deepEqual(JSON.parse(JSON.stringify(reply)), { ok: true });      // an object of the worker's own realm
  const answered = [];
  const never = (why) => () => answered.push(why);
  for (const [why, sender] of [
    ['another extension', { ...page, id: 'abcdefghijklmnopabcdefghijklmnop' }],
    ['an extension page or the worker itself (no tab)', { id: ID, url: 'chrome-extension://' + ID + '/x.html',
                                                         origin: 'chrome-extension://' + ID }],
    ['no frame', { ...page, frameId: undefined }],
    ['a tab without an id', { ...page, tab: {} }],
    ['an extension frame in a tab', { ...page, origin: 'chrome-extension://' + ID }],
    ['a file: frame', { ...page, origin: 'file://' }],
    ['an opaque origin', { ...page, origin: 'null' }],
    ['no origin', { ...page, origin: undefined }],
  ]) assert.equal(listen(message, sender, never(why)), false, why);
  for (const type of ['hello', 'credential', '__proto__', 'constructor', 'toString', 'hasOwnProperty'])
    assert.equal(listen({ type }, page, never(type)), false, type);
  for (const bad of [null, 'username_step', { type: 7 }])
    assert.equal(listen(bad, page, never(String(bad))), false);
  await new Promise((resolve) => setTimeout(resolve, 50));
  assert.deepEqual(answered, [], 'nothing else was answered');
});
