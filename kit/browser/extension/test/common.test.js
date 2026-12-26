'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const C = require('../lib/common.js');

test('origins are canonical: http(s) only, lowercase, default ports left out', () => {
  assert.equal(C.canonicalOrigin('https://Example.COM/login?x=1'), 'https://example.com');
  assert.equal(C.canonicalOrigin('https://example.com:443/'), 'https://example.com');
  assert.equal(C.canonicalOrigin('http://example.com:80'), 'http://example.com');
  assert.equal(C.canonicalOrigin('http://127.0.0.1:8080/a'), 'http://127.0.0.1:8080');
  assert.equal(C.canonicalOrigin('http://[::1]:9000/'), 'http://[::1]:9000');
  assert.equal(C.canonicalOrigin('https://xn--bcher-kva.example/'), 'https://xn--bcher-kva.example');
  assert.equal(C.canonicalOrigin('https://bücher.example/'), 'https://xn--bcher-kva.example');
});

test('opaque and non-web origins are refused', () => {
  for (const bad of ['null', '', 'file:///etc/passwd', 'chrome-extension://abc/', 'data:text/html,x', 'about:blank',
                     'javascript:alert(1)', 'https://user:pw@example.com/', 'ftp://example.com', undefined, null, 42]) {
    assert.equal(C.canonicalOrigin(bad), null, String(bad));
  }
});

test('a frame is cross-origin when its origin differs from the top level', () => {
  assert.equal(C.isCrossOrigin('https://a.example', 'https://b.example'), true);
  assert.equal(C.isCrossOrigin('https://a.example', 'https://a.example'), false);
  assert.equal(C.isCrossOrigin(null, 'https://a.example'), false);
});

test('every refusal code has words, and anything else reads as unavailable', () => {
  assert.deepEqual(C.CODES, ['agent_in_control', 'no_offer', 'expired', 'unavailable', 'refused']);
  for (const code of C.CODES) assert.ok(C.messageFor({ code }).length > 10);
  assert.match(C.messageFor({ code: 'agent_in_control' }), /Take control/);
  assert.equal(C.messageFor({ code: 'something-else' }), C.MESSAGES.unavailable);
  assert.equal(C.messageFor(null), C.MESSAGES.unavailable);
});

// ---------- the extension fills nothing (the owner's redesign) ----------

test('nothing for a fill is left: no fill grant, no deadline, no account paths', () => {
  for (const name of ['grantedFill', 'FILL_DEADLINE_MS', 'defaultAccountPath', 'validAccountPath', 'LABEL_MAX']) {
    assert.equal(name in C, false, name);
  }
});
