'use strict';
// Mocked: page.frames, page.observe, page.login_fields and every page.fill_secret verification.

const { describe, test, before, after, beforeEach } = require('node:test');
const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const { startWorld, until } = require('./support/harness');
const { Pages, normalizeOrigin } = require('../lib/pages');
const { Session } = require('../lib/cdp');

const PAGE = 'PAGE0000000000000000000000000001';
const SAME = 'FRAMESAMEORIGIN00000000000000001';
const OOPIF = 'IFRAME00000000000000000000000001';
const SECRET = 'synthetic-Fill-Value-9431';

function loginWorld() {
  return [
    {
      targetId: PAGE, url: 'http://127.0.0.1:9/login', title: 'login',
      frames: [
        { id: PAGE, url: 'http://127.0.0.1:9/login', securityOrigin: 'http://127.0.0.1:9', loaderId: 'L-MAIN' },
        { id: SAME, parentId: PAGE, url: 'http://127.0.0.1:9/inner', securityOrigin: 'http://127.0.0.1:9', loaderId: 'L-SAME' },
      ],
      nodes: [
        { backendNodeId: 10, frameId: PAGE, nodeName: 'INPUT', attributes: ['type', 'email', 'name', 'user', 'autocomplete', 'username', 'value', 'prefilled-default'], state: { type: 'email', form: 0 } },
        { backendNodeId: 11, frameId: PAGE, nodeName: 'INPUT', attributes: ['type', 'password', 'name', 'pw', 'id', 'password'], state: { type: 'password', form: 0 } },
        { backendNodeId: 12, frameId: PAGE, nodeName: 'INPUT', attributes: ['type', 'text', 'name', 'nickname'], state: { type: 'text', visible: false, form: 1 } },
        { backendNodeId: 13, frameId: PAGE, nodeName: 'INPUT', attributes: ['type', 'text', 'name', 'login-disabled'], state: { type: 'text', disabled: true, form: 1 } },
        { backendNodeId: 14, frameId: PAGE, nodeName: 'BUTTON', attributes: ['type', 'submit'], state: {} },
        { backendNodeId: 15, frameId: PAGE, nodeName: 'INPUT', attributes: ['type', 'checkbox', 'name', 'remember'], state: { type: 'checkbox', form: 0 } },
        { backendNodeId: 16, frameId: SAME, nodeName: 'INPUT', attributes: ['type', 'password'], state: { type: 'password', form: 0 } },
        { backendNodeId: 17, frameId: PAGE, nodeName: 'INPUT', attributes: ['type', 'text', 'name', 'username-ro'], state: { type: 'text', readOnly: true, form: 1 } },
        { backendNodeId: 18, frameId: PAGE, nodeName: 'INPUT', attributes: ['type', 'hidden', 'name', 'csrf', 'value', 'csrf-token-value'], state: { type: 'hidden', visible: false, form: 0 } },
        { backendNodeId: 19, frameId: PAGE, nodeName: 'INPUT', attributes: ['type', 'text', 'name', 'q'], state: { type: 'text', form: 2, unfocusable: true } },
        { backendNodeId: 21, frameId: PAGE, nodeName: 'INPUT', attributes: ['type', 'password', 'name', 'pw2'], state: { type: 'password', form: 3, dropsInput: true } },
      ],
    },
    {
      targetId: OOPIF, type: 'iframe', parentFrameId: PAGE, url: 'http://localhost:9/frame', title: '',
      frames: [{ id: OOPIF, url: 'http://localhost:9/frame', securityOrigin: 'http://localhost:9', loaderId: 'L-OOPIF' }],
      nodes: [{ backendNodeId: 20, frameId: OOPIF, nodeName: 'INPUT', attributes: ['type', 'password', 'name', 'pw'], state: { type: 'password' } }],
    },
  ];
}

const fill = (over = {}) => ({ target_id: PAGE, frame_id: PAGE, backend_node_id: 11, expected_origin: 'http://127.0.0.1:9', loader_id: 'L-MAIN', value: SECRET, ...over });

describe('origin parsing', () => {
  test('expected_origin must be exactly an http(s) origin', () => {
    assert.equal(normalizeOrigin('https://example.com'), 'https://example.com');
    assert.equal(normalizeOrigin('https://example.com/'), 'https://example.com');
    assert.equal(normalizeOrigin('https://example.com:443'), 'https://example.com');
    assert.equal(normalizeOrigin('http://127.0.0.1:9'), 'http://127.0.0.1:9');
    for (const bad of ['', 'example.com', 'https://example.com/login', 'https://a@example.com', 'https://example.com?x', 'file:///x', 'null', ' https://example.com', 'chrome-extension://abc/'])
      assert.equal(normalizeOrigin(bad), null, bad);
  });
});

describe('page observation', () => {
  let w;
  before(async () => { w = await startWorld({ pages: loginWorld() }); });
  after(async () => { await w.close(); });

  test('page.frames follows out-of-process iframes and reports CDP origins', async () => {
    const r = await w.engine.call('page.frames', { target_id: PAGE });
    assert.deepEqual(r.frames.map(f => [f.frame_id, f.parent_frame_id, f.security_origin, f.loader_id, f.host_target_id]), [
      [PAGE, null, 'http://127.0.0.1:9', 'L-MAIN', PAGE],
      [SAME, PAGE, 'http://127.0.0.1:9', 'L-SAME', PAGE],
      [OOPIF, PAGE, 'http://localhost:9', 'L-OOPIF', OOPIF],
    ]);
  });

  test('page.observe', async () => {
    assert.deepEqual(await w.engine.call('page.observe', { target_id: PAGE }), {
      target_id: PAGE, frame_id: PAGE, url: 'http://127.0.0.1:9/login', origin: 'http://127.0.0.1:9', loader_id: 'L-MAIN', title: 'login',
    });
    assert.equal((await w.engine.rpc('page.observe', { target_id: 'NOPE' })).error.data.refusal, 'target_gone');
    assert.equal((await w.engine.rpc('page.observe', { target_id: OOPIF })).error.data.refusal, 'not_a_page');
  });

  test('page.login_fields finds candidates without reading values', async () => {
    // The sessions this call opened, not a count: an unrelated background session (a certificate scan) may detach
    // meanwhile and must not decide the check.
    const before = new Set(w.fake.sessions.keys());
    const r = await w.engine.call('page.login_fields', { target_id: PAGE });
    const got = r.fields.map(f => [f.backend_node_id, f.kind, f.frame_id, f.origin, f.visible, f.enabled]);
    assert.deepEqual(got, [
      [10, 'username', PAGE, 'http://127.0.0.1:9', true, true],
      [11, 'password', PAGE, 'http://127.0.0.1:9', true, true],
      [13, 'username', PAGE, 'http://127.0.0.1:9', true, false],
      [17, 'username', PAGE, 'http://127.0.0.1:9', true, false],
      [21, 'password', PAGE, 'http://127.0.0.1:9', true, true],
      [16, 'password', SAME, 'http://127.0.0.1:9', true, true],
      [20, 'password', OOPIF, 'http://localhost:9', true, true],
    ]);
    const text = JSON.stringify(r);
    assert.ok(!text.includes('prefilled-default') && !text.includes('csrf-token-value'), 'no value attribute is reported');
    assert.ok(r.fields.every(f => !('value' in f.attributes)));
    assert.deepEqual(r.fields[0].attributes, { type: 'email', name: 'user', autocomplete: 'username' });
    assert.ok(!w.fake.log.some(m => m.method === 'Runtime.callFunctionOn' && /\.value\b/.test(m.params.functionDeclaration) && !/ce:verify/.test(m.params.functionDeclaration)));
    assert.deepEqual([...w.fake.sessions.keys()].filter(id => !before.has(id)), [], 'observation sessions were detached');
  });
});

describe('the remote address of each document (PES #149 R12)', () => {
  let w;
  before(async () => { w = await startWorld({ pages: loginWorld() }); });
  after(async () => { await w.close(); });

  // The engine's watchers on the page and on the out-of-process iframe have enabled Network (bodies not kept).
  const watching = async target => {
    const { until } = require('./support/harness');
    // Not Playwright's own sessions, which Chromium attached on its own (auto-attach).
    const mine = () => w.fake.sessionsFor(target).filter(s => s.network && !(s.parent && s.parent.autoChildren.has(s.id)));
    await until(() => mine().length === 1, 5000, `a Network watcher on ${target}`);
    assert.deepEqual(mine()[0].network, { maxTotalBufferSize: 0, maxResourceBufferSize: 0 });
  };
  const addresses = async () => Object.fromEntries((await w.engine.call('page.login_fields', { target_id: PAGE })).fields
    .map(f => [f.backend_node_id, f.remote_address]));

  test('no document response seen: every field says null', async () => {
    await watching(PAGE);
    await watching(OOPIF);
    assert.ok(Object.values(await addresses()).every(a => a === null));
  });

  test('page.login_fields gives each field its own document\'s address, from the page and the iframe watchers', async () => {
    // The main document, a same-process frame (reported on the page's session) and the out-of-process iframe's own.
    assert.equal(w.fake.documentResponse(PAGE, { frameId: PAGE, loaderId: 'L-MAIN', remoteIPAddress: '192.0.2.60' }), 1);
    w.fake.documentResponse(PAGE, { frameId: SAME, loaderId: 'L-SAME', remoteIPAddress: '[fd00::5]' });
    w.fake.documentResponse(OOPIF, { frameId: OOPIF, loaderId: 'L-OOPIF', remoteIPAddress: '203.0.113.9' });
    // Neither another document of the same frame nor a subresource of this one changes it.
    w.fake.documentResponse(PAGE, { frameId: PAGE, loaderId: 'L-OLD', remoteIPAddress: '198.51.100.1' });
    w.fake.documentResponse(PAGE, { frameId: PAGE, loaderId: 'L-MAIN', remoteIPAddress: '198.51.100.2', type: 'XHR' });
    const { until } = require('./support/harness');
    await until(async () => (await addresses())[20] !== null, 5000, 'the addresses to arrive');
    const got = await addresses();
    assert.equal(got[10], '192.0.2.60');
    assert.equal(got[11], '192.0.2.60');
    assert.equal(got[16], 'fd00::5', 'IPv6 without brackets');
    assert.equal(got[20], '203.0.113.9');
  });

  test('a document response without an address leaves the document unknown', async () => {
    w.fake.documentResponse(PAGE, { frameId: SAME, loaderId: 'L-SAME' });
    const { until } = require('./support/harness');
    await until(async () => (await addresses())[16] === null, 5000, 'the address to be dropped');
    assert.equal((await addresses())[10], '192.0.2.60');
  });

  test('an iframe that moves back into its parent\'s process keeps the address of the document it moved with', async () => {
    // The iframe's watcher saw the response; then Chromium ends the iframe target and the frame, with that document,
    // is in the page's own tree.
    w.fake.documentResponse(OOPIF, { frameId: OOPIF, loaderId: 'L-MOVED', remoteIPAddress: '192.0.2.67' });
    await new Promise(r => setTimeout(r, 100));
    w.fake.removeTarget(OOPIF);
    const page = w.fake.targets.get(PAGE);
    page.frames.push({ id: OOPIF, parentId: PAGE, url: 'http://127.0.0.1:9/moved', securityOrigin: 'http://127.0.0.1:9', loaderId: 'L-MOVED' });
    page.nodes.set(30, { backendNodeId: 30, frameId: OOPIF, nodeName: 'INPUT', attributes: ['type', 'password'], value: '',
      state: { type: 'password', form: 0, visible: true, disabled: false, readOnly: false, connected: true } });
    const { until } = require('./support/harness');
    await until(async () => (await addresses())[30] !== undefined, 5000, 'the moved frame to be listed');
    assert.equal((await addresses())[30], '192.0.2.67');
  });
});

describe('page.fill_secret', () => {
  let w;
  before(async () => { w = await startWorld({ pages: loginWorld() }); });
  after(async () => { await w.close(); });
  beforeEach(() => {
    w.fake.hooks = {};
    for (const t of w.fake.targets.values()) for (const n of t.nodes.values()) n.value = '';
  });

  const inserts = () => w.fake.sent('Input.insertText');
  async function refusedWith(params, code) {
    const before = inserts().length;
    const r = await w.engine.rpc('page.fill_secret', params);
    assert.ok(r.error, `expected ${code}`);
    assert.equal(r.error.code, -32001);
    assert.deepEqual(r.error.data, { refusal: code });
    assert.equal(r.error.message, code);
    assert.equal(inserts().length, before, 'nothing was typed');
  }

  test('fills a visible password field after every check', async () => {
    const before = new Set(w.fake.sessions.keys());
    const r = await w.engine.call('page.fill_secret', fill());
    assert.deepEqual(r, { filled: true, origin: 'http://127.0.0.1:9', frame_id: PAGE });
    assert.equal(w.fake.targets.get(PAGE).nodes.get(11).value, SECRET);
    const sentWithValue = w.fake.log.filter(m => m.raw.includes(SECRET));
    assert.deepEqual(sentWithValue.map(m => m.method), ['Input.insertText'], 'the value reached the browser only as Input.insertText');
    assert.deepEqual([...w.fake.sessions.keys()].filter(id => !before.has(id)), [], 'fill sessions were detached');
  });

  test('CE\'s GET guard is set on the field\'s form before the value goes in (VIEWER2-1)', async () => {
    const before = w.fake.log.length;
    await w.engine.call('page.fill_secret', fill());
    const steps = w.fake.log.slice(before).map(m => m.method === 'Runtime.callFunctionOn'
      ? (/\/\*ce:(\w+)\*\//.exec(m.params.functionDeclaration) || [])[1] : m.method);
    assert.ok(steps.includes('guard') && steps.indexOf('guard') < steps.indexOf('Input.insertText'), steps.join(' '));
    assert.equal(w.fake.targets.get(PAGE).guarded.at(-1), 11);
  });

  test('fills inside an out-of-process iframe through that frame\'s target', async () => {
    const r = await w.engine.call('page.fill_secret', fill({ frame_id: OOPIF, backend_node_id: 20, expected_origin: 'http://localhost:9', loader_id: 'L-OOPIF' }));
    assert.equal(r.origin, 'http://localhost:9');
    const insert = inserts().pop();
    assert.equal(w.fake.sessions.get(insert.sessionId) === undefined ? 'detached' : 'live', 'detached');
    assert.equal(w.fake.targets.get(OOPIF).nodes.get(20).value, SECRET);
  });

  test('origin mismatch: scheme, host and port must all match', async () => {
    await refusedWith(fill({ expected_origin: 'http://localhost:9' }), 'origin_mismatch');
    await refusedWith(fill({ expected_origin: 'https://127.0.0.1:9' }), 'origin_mismatch');
    await refusedWith(fill({ expected_origin: 'http://127.0.0.1:10' }), 'origin_mismatch');
    await refusedWith(fill({ frame_id: OOPIF, backend_node_id: 20, expected_origin: 'http://127.0.0.1:9', loader_id: 'L-OOPIF' }), 'origin_mismatch');
  });

  test('navigation: stale loader, vanished frame, or a navigation during the fill', async () => {
    await refusedWith(fill({ loader_id: 'L-OLD' }), 'navigated');
    await refusedWith(fill({ frame_id: 'NO-SUCH-FRAME' }), 'navigated');
    w.fake.hooks['DOM.focus'] = (p, { target }) => { target.frames[0].loaderId = 'L-MAIN-2'; };
    await refusedWith(fill(), 'navigated');
    w.fake.targets.get(PAGE).frames[0].loaderId = 'L-MAIN';
    w.fake.hooks['DOM.focus'] = (p, { target }) => { target.frames[0].securityOrigin = 'http://evil.test:9'; };
    await refusedWith(fill(), 'origin_mismatch');
    w.fake.targets.get(PAGE).frames[0].securityOrigin = 'http://127.0.0.1:9';
  });

  test('wrong node: not an input, unknown, other frame, wrong type', async () => {
    await refusedWith(fill({ backend_node_id: 14 }), 'not_an_input');
    await refusedWith(fill({ backend_node_id: 999 }), 'not_an_input');
    await refusedWith(fill({ backend_node_id: 16 }), 'not_an_input');
    await refusedWith(fill({ backend_node_id: 15 }), 'not_an_input');
    await refusedWith(fill({ backend_node_id: 18 }), 'not_an_input');
    await refusedWith(fill({ frame_id: OOPIF, backend_node_id: 11, expected_origin: 'http://localhost:9', loader_id: 'L-OOPIF' }), 'not_an_input');
  });

  test('hidden, disabled, read-only, unfocusable, input that does not take', async () => {
    await refusedWith(fill({ backend_node_id: 12 }), 'hidden');
    await refusedWith(fill({ backend_node_id: 13 }), 'disabled');
    await refusedWith(fill({ backend_node_id: 17 }), 'disabled');
    await refusedWith(fill({ backend_node_id: 19 }), 'focus_failed');
    const r = await w.engine.rpc('page.fill_secret', fill({ backend_node_id: 21 }));
    assert.deepEqual(r.error.data, { refusal: 'not_filled' });
  });

  test('target gone, and a target that is not a page', async () => {
    await refusedWith(fill({ target_id: 'PAGE-GONE' }), 'target_gone');
    await refusedWith(fill({ target_id: OOPIF }), 'not_a_page');
  });

  test('bad parameters are refused without echoing them', async () => {
    for (const p of [fill({ value: '' }), fill({ value: 42 }), fill({ backend_node_id: '11' }), fill({ expected_origin: 'http://127.0.0.1:9/login' }), fill({ loader_id: undefined })]) {
      const r = await w.engine.rpc('page.fill_secret', p);
      assert.equal(r.error.code, -32602);
      assert.ok(!JSON.stringify(r).includes(SECRET));
    }
  });

  test('an unexpected CDP failure becomes fill_failed without detail', async () => {
    w.fake.hooks['Input.insertText'] = p => { throw Object.assign(new Error(`renderer rejected ${p.text}`), { code: -32000 }); };
    const r = await w.engine.rpc('page.fill_secret', fill());
    assert.deepEqual(r.error.data, { reason: 'fill_failed' });
    assert.equal(r.error.message, 'fill_failed');
  });
});

// ---- one-time-code fields, page signals, submit and clear --------------------------------------

const CODE_PAGE = 'PAGE0000000000000000000000000002';
const CODE_SECRET = '012345';

function codeWorld() {
  return [{
    targetId: CODE_PAGE, url: 'http://127.0.0.1:9/2fa', title: '2fa',
    frames: [{ id: CODE_PAGE, url: 'http://127.0.0.1:9/2fa', securityOrigin: 'http://127.0.0.1:9', loaderId: 'L-2FA' }],
    signals: { [CODE_PAGE]: { error_count: 1, passkey: true } },
    nodes: [
      { backendNodeId: 30, frameId: CODE_PAGE, nodeName: 'INPUT', attributes: ['type', 'text', 'autocomplete', 'one-time-code', 'maxlength', '6'], state: { type: 'text', form: 0, maxLength: 6 } },
      { backendNodeId: 31, frameId: CODE_PAGE, nodeName: 'INPUT', attributes: ['type', 'tel', 'name', 'otpCode'], state: { type: 'tel', form: 0 } },
      { backendNodeId: 32, frameId: CODE_PAGE, nodeName: 'INPUT', attributes: ['type', 'text', 'inputmode', 'numeric', 'maxlength', '1'], state: { type: 'text', form: 1, maxLength: 1 } },
      { backendNodeId: 33, frameId: CODE_PAGE, nodeName: 'INPUT', attributes: ['type', 'text', 'name', 'postal_code'], state: { type: 'text', form: 2 } },
      { backendNodeId: 34, frameId: CODE_PAGE, nodeName: 'INPUT', attributes: ['type', 'tel', 'name', 'phone', 'inputmode', 'numeric', 'maxlength', '10'], state: { type: 'tel', form: 2, maxLength: 10 } },
      { backendNodeId: 35, frameId: CODE_PAGE, nodeName: 'INPUT', attributes: ['type', 'number', 'name', 'verificationCode'], state: { type: 'number', form: 3 } },
      { backendNodeId: 36, frameId: CODE_PAGE, nodeName: 'BUTTON', attributes: ['type', 'submit'], state: { submit: true, form: 0 } },
      { backendNodeId: 37, frameId: CODE_PAGE, nodeName: 'INPUT', attributes: ['type', 'text', 'name', 'code', 'id', 'noform'], state: { type: 'text', form: -1 } },
      { backendNodeId: 38, frameId: CODE_PAGE, nodeName: 'INPUT', attributes: ['type', 'text', 'name', 'sticky-code'], state: { type: 'text', form: 3, keepsValue: true } },
    ],
  }];
}

const at = (over = {}) => ({ target_id: CODE_PAGE, frame_id: CODE_PAGE, backend_node_id: 30, expected_origin: 'http://127.0.0.1:9', loader_id: 'L-2FA', ...over });

// Minimal rendered DOM fixtures for the *actual* function sent to Chromium, not scripted signals.
// These cover the text/layout APIs used by FN_SIGNALS; no page scripts or input values are run/read.
function signalElement(tag, content = [], attrs = {}) {
  const children = typeof content === 'string' ? [{ nodeType: 3, textContent: content }] : content;
  const element = {
    nodeType: 1, tagName: tag.toUpperCase(), isConnected: true, childNodes: children, attrs,
    style: { display: attrs.display || 'block', visibility: attrs.visibility || 'visible', opacity: attrs.opacity || '1' },
    getBoundingClientRect() { return { width: attrs.hidden ? 0 : 100, height: attrs.hidden ? 0 : 20 }; },
    checkVisibility() {
      return !attrs.hidden && this.style.display !== 'none' && this.style.visibility !== 'hidden' && this.style.opacity !== '0'
        && (!this.parentElement || this.parentElement.checkVisibility());
    },
    getAttribute(name) { return attrs[name] || null; },
    matches(selector) {
      return selector.split(',').some(s => {
        s = s.trim();
        return s === '*' || s.toUpperCase() === this.tagName || /^\[role=["']?main["']?\]$/.test(s) && attrs.role === 'main';
      });
    },
    querySelectorAll(selector) {
      return children.filter(c => c.nodeType === 1).flatMap(c => [ ...(c.matches(selector) ? [c] : []), ...c.querySelectorAll(selector) ]);
    },
    querySelector(selector) { return this.querySelectorAll(selector)[0] || null; },
    get textContent() { return children.map(c => c.textContent).join(''); },
    get innerText() {
      // Chromium innerText includes opacity:0 text; checkVisibility is what excludes it.
      if (attrs.hidden || this.style.display === 'none' || this.style.visibility === 'hidden' || this.tagName === 'INPUT') return '';
      return children.map(c => c.nodeType === 3 ? c.textContent : c.innerText).filter(Boolean).join('\n');
    },
    get value() { throw new Error('signal observation must not read input values'); },
  };
  for (const child of children) child.parentElement = element;
  return element;
}

function signalDocument(lines, extra = []) {
  const body = signalElement('body', [signalElement('main', lines.map(line => typeof line === 'string' ? signalElement('p', line) : line)), ...extra]);
  return { body, readyState: 'complete', querySelectorAll: s => body.querySelectorAll(s), querySelector: s => body.querySelector(s) };
}

describe('visible device challenge observations (#454 P7)', () => {
  let w, documents;
  before(async () => { w = await startWorld({ pages: loginWorld() }); });
  after(async () => { await w.close(); });
  beforeEach(() => {
    documents = { [PAGE]: signalDocument(['Sign in']), [SAME]: signalDocument([]), [OOPIF]: signalDocument([]) };
    w.fake.hooks['Runtime.callFunctionOn'] = (p, { fake }) => {
      if (!p.functionDeclaration.includes('/*ce:signals*/')) return;
      const document = documents[fake.contexts.get(p.executionContextId).frameId];
      const result = require('node:vm').runInNewContext('(' + p.functionDeclaration + ')()', {
        document, getComputedStyle: el => el.style,
      });
      return { result: { type: 'object', value: result } };
    };
  });
  const observe = async () => (await w.engine.call('page.login_fields', { target_id: PAGE })).signals;

  test('quotes the visible phone prompt and its attached 15 despite alternative numbers', async () => {
    const lines = [
      'Check your Samsung phone',
      'Tap Yes on the notification, then tap the number 15 on your phone to verify it’s you.',
      'Your phone may show alternatives 1, 15, 9.',
      'Expires in 2 minutes',
    ];
    documents[PAGE] = signalDocument(lines);
    assert.deepEqual((await observe()).device_challenge, {
      prompt: lines.join('\n'), number: '15', device: 'Samsung phone', expiry: 'Expires in 2 minutes',
    });
  });

  test('a single standalone match element is readable, several candidates are ambiguous', async () => {
    const lines = ['Check your phone', 'Match the number shown on your phone.', '15', 'Alternatives: 1, 15, 9'];
    documents[PAGE] = signalDocument(lines);
    assert.equal((await observe()).device_challenge.number, '15');
    documents[PAGE] = signalDocument([...lines, '9']);
    assert.equal((await observe()).device_challenge.number, null);
    documents[PAGE] = signalDocument(['Check your phone', 'Tap Yes, then tap the number 15 or 9 on your phone.']);
    assert.equal((await observe()).device_challenge.number, null);
  });

  test('Match the number alone identifies a device challenge with a standalone 15', async () => {
    const lines = ['Match the number', '15'];
    documents[PAGE] = signalDocument(lines);
    assert.deepEqual((await observe()).device_challenge, { prompt: lines.join('\n'), number: '15', device: null, expiry: null });
  });

  test('only one to three ASCII digits are returned, without discarding an otherwise readable prompt', async () => {
    for (const lines of [
      ['Check your phone', 'Match the number', '1234'],
      ['Check your phone', 'Tap Yes, then tap 1234 on your phone.'],
      ['Check your phone', 'Match the number', '１５'],
      ['Check your phone', 'Tap Yes, then tap 15.5 on your phone.'],
    ]) {
      documents[PAGE] = signalDocument(lines);
      assert.deepEqual((await observe()).device_challenge, { prompt: lines.join('\n'), number: null, device: null, expiry: null });
    }
  });

  test('an attached number remains clear when its instruction also names a model and expiry', async () => {
    documents[PAGE] = signalDocument([
      'Check your Samsung phone',
      'Tap Yes, then tap 15 on your Samsung phone before this prompt expires in 30 seconds.',
    ]);
    assert.equal((await observe()).device_challenge.number, '15');
  });

  test('no number, model digits and expiry digits never become a match number', async () => {
    for (const lines of [
      ['Check your phone', 'Tap Yes on the notification.'],
      ['Check your Samsung phone', 'Tap Yes on the notification.', 'Expires in 30 seconds'],
      ['Check your phone', 'Match the number shown on your phone.', 'Expires in', '30', 'seconds'],
    ]) {
      documents[PAGE] = signalDocument(lines);
      assert.equal((await observe()).device_challenge.number, null);
    }
  });

  test('a split Spanish countdown does not supply the match number', async () => {
    documents[PAGE] = signalDocument(['Check your phone', 'Match the number', '15', 'Quedan', '30', 'segundos']);
    assert.equal((await observe()).device_challenge.number, '15');
  });

  test('the next observation carries the new prompt and number, then clears a missing number', async () => {
    for (const number of ['15', '9', null]) {
      const lines = ['Check your phone', number ? `Tap Yes, then tap ${number} on your phone.` : 'Tap Yes on the notification.'];
      documents[PAGE] = signalDocument(lines);
      assert.deepEqual((await observe()).device_challenge, { prompt: lines.join('\n'), number, device: null, expiry: null });
    }
    documents[PAGE] = signalDocument(['Sign in']);
    assert.equal('device_challenge' in await observe(), false);
  });

  test('hidden text and form controls cannot supply prompt text or a number', async () => {
    const lines = ['Check your phone', 'Tap Yes, then match the number shown on your phone.'];
    documents[PAGE] = signalDocument([
      ...lines,
      signalElement('div', 'Hidden approval 42', { display: 'none' }),
      signalElement('div', 'Hidden expiry 43', { visibility: 'hidden' }),
      signalElement('div', '44', { opacity: '0' }),
      signalElement('input', [], { value: '45' }),
      signalElement('textarea', 'textarea secret 46'),
      signalElement('select', [signalElement('option', 'selected secret 47')]),
    ]);
    const signals = await observe();
    assert.deepEqual(signals.device_challenge, { prompt: lines.join('\n'), number: null, device: null, expiry: null });
    assert.doesNotMatch(JSON.stringify(signals), /Hidden|secret|4[2-7]/);
  });

  test('omits unreadable or overlong challenges and never clips a quoted prompt', async () => {
    const prefix = 'Check your phone\nTap Yes on the notification.\n';
    documents[PAGE] = signalDocument([prefix + 'x'.repeat(1600 - prefix.length)]);
    assert.equal((await observe()).device_challenge.prompt.length, 1600);
    documents[PAGE] = signalDocument([prefix + 'x'.repeat(1601 - prefix.length)]);
    assert.equal('device_challenge' in await observe(), false);
    documents[PAGE] = signalDocument([signalElement('div', 'Check your phone\nTap Yes, then tap 15.', { display: 'none' })]);
    assert.equal('device_challenge' in await observe(), false);
    const device = 'Samsung ' + 'X'.repeat(160);
    const expiry = 'Expires in ' + '1'.repeat(160) + ' seconds';
    documents[PAGE] = signalDocument([`Check your ${device}`, 'Tap Yes on the notification.', expiry]);
    assert.deepEqual((await observe()).device_challenge, {
      prompt: `Check your ${device}\nTap Yes on the notification.\n${expiry}`, number: null, device: null, expiry: null,
    });
  });

  test('an unreadable nested part omits the challenge instead of silently dropping visible instructions', async () => {
    documents[PAGE] = signalDocument([
      'Check your phone',
      signalElement('div', [
        signalElement('p', 'Tap Yes on the notification.'),
        signalElement('textarea', 'private default'),
        signalElement('p', 'Then match the number shown on your phone.'),
      ]),
    ]);
    assert.equal('device_challenge' in await observe(), false);
  });

  test('iframe challenges are never attributed to the main frame, even when it also asks for approval', async () => {
    for (const frame of [SAME, OOPIF]) documents[frame] = signalDocument(['Check your phone', 'Tap Yes, then tap 15 on your phone.']);
    assert.equal('device_challenge' in await observe(), false);
    documents[PAGE] = signalDocument(['Check your phone', 'Tap Yes on the notification.']);
    assert.equal((await observe()).device_challenge.number, null);
  });

  test('non-device pages keep the existing signal shape', async () => {
    assert.deepEqual(await observe(), { error_count: 0, captcha: false, passkey: false, device_approval: false, signed_in: false, ready: true });
  });
});

describe('one-time codes, signals, submit and clear', () => {
  let w;
  before(async () => { w = await startWorld({ pages: [...loginWorld(), ...codeWorld()] }); });
  after(async () => { await w.close(); });
  beforeEach(() => {
    w.fake.hooks = {};
    for (const t of w.fake.targets.values()) { t.submitted = []; for (const n of t.nodes.values()) n.value = ''; }
  });

  test('a code-only signal needs one main-frame field and an explicit rendered OTP instruction', async () => {
    const target = w.fake.targets.get(CODE_PAGE);
    const original = target.nodes;
    const code = { ...original.get(30), attributes: ['type', 'text'] };
    const look = () => w.engine.call('page.login_fields', { target_id: CODE_PAGE });
    let instruction = signalElement('p', 'Enter the code from your authenticator app');
    let sameSection = true;
    w.fake.hooks['Runtime.callFunctionOn'] = p => {
      if (!p.functionDeclaration.includes('/*ce:signals*/')) return;
      const input = signalElement('input');
      const section = signalElement('section', sameSection ? [instruction, input] : [input]);
      const document = signalDocument([section], sameSection ? [] : [instruction]);
      const result = require('node:vm').runInNewContext('(' + p.functionDeclaration + ')(field)', {
        document, field: p.arguments?.length ? input : null, getComputedStyle: el => el.style,
      });
      return { result: { type: 'object', value: result } };
    };
    try {
      target.nodes = new Map([[30, code]]);
      let page = await look();
      assert.equal(page.signals.code_only, 30);
      assert.deepEqual(page.fields[0].reasons, ['visible one-time-code prompt']);
      sameSection = false;
      assert.equal((await look()).signals.code_only, undefined, 'instructions outside the sign-in section');
      sameSection = true;
      code.attributes = ['type', 'text', 'name', 'q', 'placeholder', 'Search docs'];
      assert.equal((await look()).signals.code_only, undefined, 'a search box beside help text');
      code.attributes = ['type', 'text'];
      const checkbox = { ...original.get(33), state: { ...original.get(33).state, type: 'checkbox' } };
      target.nodes.set(checkbox.backendNodeId, checkbox);
      assert.equal((await look()).signals.code_only, 30, 'a Remember this device checkbox is not an entry field');
      target.nodes.delete(checkbox.backendNodeId);
      for (const other of [original.get(31), original.get(33),
        { ...original.get(33), state: { ...original.get(33).state, type: 'password', visible: false } }]) {
        target.nodes.set(other.backendNodeId, other);
        assert.equal((await look()).signals.code_only, undefined);
        target.nodes.delete(other.backendNodeId);
      }
      instruction = signalElement('p', 'Enter the code from your authenticator app', { opacity: '0' });
      assert.equal((await look()).signals.code_only, undefined);
      instruction = signalElement('p', 'Enter the verification code');
      code.attributes = ['type', 'text', 'name', 'code', 'inputmode', 'numeric', 'maxlength', '6'];
      assert.equal((await look()).signals.code_only, undefined);
      target.nodes.set(30, original.get(30));
      assert.equal((await look()).signals.code_only, 30);
    } finally {
      target.nodes = original;
    }
  });

  test('OTP help elsewhere in the same app root is not an instruction for an ordinary field', async () => {
    const target = w.fake.targets.get(CODE_PAGE);
    const original = target.nodes;
    const input = signalElement('input');
    const instruction = signalElement('p', 'Enter the code from your authenticator app');
    const app = signalElement('div', [signalElement('div', [input]), instruction]);
    let document = signalDocument([app]);
    w.fake.hooks['Runtime.callFunctionOn'] = p => {
      if (!p.functionDeclaration.includes('/*ce:signals*/')) return;
      const result = require('node:vm').runInNewContext('(' + p.functionDeclaration + ')(field)', {
        document, field: p.arguments?.length ? input : null, getComputedStyle: el => el.style,
      });
      return { result: { type: 'object', value: result } };
    };
    try {
      target.nodes = new Map([[30, { ...original.get(30), attributes: ['type', 'text'] }]]);
      const look = () => w.engine.call('page.login_fields', { target_id: CODE_PAGE });
      const page = await look();
      assert.equal(page.signals.code_only, undefined);
      assert.deepEqual(page.fields, []);

      document = signalDocument([signalElement('div', [input, instruction])]);
      assert.equal((await look()).signals.code_only, undefined);

      document = signalDocument([signalElement('section', [signalElement('div', [input]), instruction])]);
      assert.equal((await look()).signals.code_only, undefined);

      input.form = signalElement('form', [signalElement('div', [input])]);
      document = signalDocument([signalElement('section', [instruction, input.form])]);
      assert.equal((await look()).signals.code_only, 30);

      const unrelated = signalElement('form', [
        signalElement('input', [], { id: 'other-otp', type: 'hidden' }),
      ]);
      const unrelatedLabel = signalElement('label', 'Enter the code from your authenticator app', { for: 'other-otp' });
      document = signalDocument([signalElement('section', [unrelatedLabel, input.form, unrelated])]);
      assert.equal((await look()).signals.code_only, undefined);

      document = signalDocument([signalElement('section', [instruction, input.form, unrelated])]);
      assert.equal((await look()).signals.code_only, undefined);

      const label = signalElement('label', 'Enter the code from your authenticator app');
      input.labels = [label];
      document = signalDocument([signalElement('div', [label, input])]);
      assert.equal((await look()).signals.code_only, 30);

      delete input.labels;
      input.attrs['aria-describedby'] = 'code-prompt';
      input.getRootNode = () => ({ getElementById: id => id === 'code-prompt' ? instruction : null });
      document = signalDocument([signalElement('div', [input, instruction])]);
      assert.equal((await look()).signals.code_only, 30);
    } finally {
      target.nodes = original;
    }
  });

  test('code fields are found by autocomplete, their names and short numeric inputs, never postal or phone fields', async () => {
    const r = await w.engine.call('page.login_fields', { target_id: CODE_PAGE });
    assert.deepEqual(r.fields.map(f => [f.backend_node_id, f.kind, f.max_length]), [
      [30, 'code', 6], [31, 'code', null], [32, 'code', 1], [34, 'username', 10], [35, 'code', null], [37, 'code', null], [38, 'code', null],
    ]);
    assert.deepEqual(r.fields[0].reasons, ['autocomplete=one-time-code']);
    assert.deepEqual(r.fields[1].reasons, ['name looks like a one-time code']);
    assert.deepEqual(r.fields[2].reasons, ['inputmode=numeric, maxlength=1']);
    assert.equal(r.fields[0].attributes.maxlength, '6');
    assert.deepEqual(r.signals, { error_count: 1, captcha: false, passkey: true, device_approval: false, signed_in: false, ready: true });
    assert.deepEqual([r.loader_id, r.origin], ['L-2FA', 'http://127.0.0.1:9']);
  });

  test('a dialog that asks for a sign-in code makes its unnamed field a code field beside other fields (#1250)', async () => {
    const target = w.fake.targets.get(CODE_PAGE);
    const original = target.nodes;
    const held = { ...original.get(30), state: { ...original.get(30).state, dialog: true, dialogCode: true } };
    const look = async attributes => {
      target.nodes = new Map([[30, { ...held, attributes }], [31, original.get(31)]]);
      return (await w.engine.call('page.login_fields', { target_id: CODE_PAGE })).fields.map(f => [f.backend_node_id, f.kind, f.dialog, f.dialog_code]);
    };
    try {
      assert.deepEqual(await look(['type', 'text']), [[30, 'code', true, true], [31, 'code', undefined, undefined]]);
      assert.deepEqual(await look(['type', 'text', 'name', 'promo']), [[31, 'code', undefined, undefined]]);
      assert.deepEqual(await look(['type', 'text', 'name', 'username']), [[30, 'username', true, undefined], [31, 'code', undefined, undefined]]);
      // A code-like box in a dialog that asks for no sign-in code, and one that names itself a one-time code.
      held.state = { ...held.state, dialogCode: false, maxLength: 5 };
      assert.deepEqual((await look(['type', 'text', 'name', 'code', 'inputmode', 'numeric']))[0], [30, 'code', true, undefined]);
      assert.deepEqual((await look(['type', 'text', 'autocomplete', 'one-time-code']))[0], [30, 'code', true, true]);
    } finally {
      target.nodes = original;
    }
  });

  test('a field in a dialog carries the number of its dialog, and other fields carry none (#1312)', async () => {
    const target = w.fake.targets.get(CODE_PAGE);
    const original = target.nodes;
    const node = (id, state) => [id, { ...original.get(30), attributes: { type: 'password' }, state: { ...original.get(30).state, type: 'password', ...state } }];
    try {
      target.nodes = new Map([node(30, { dialog: true, dialogIndex: 1 }), node(31, {}), node(32, { dialog: true })]);
      assert.deepEqual((await w.engine.call('page.login_fields', { target_id: CODE_PAGE })).fields
        .map(f => [f.dialog, f.dialog_index]), [[true, 1], [undefined, undefined], [true, undefined]]);
    } finally {
      target.nodes = original;
    }
  });

  test('an isolated document read exception makes the login field observation incomplete', async () => {
    w.fake.hooks['Runtime.callFunctionOn'] = ({ functionDeclaration }) => {
      if (!functionDeclaration.includes('/*ce:describe*/')) return;
      return {
        result: { type: 'object', subtype: 'error', description: 'synthetic document read failure' },
        exceptionDetails: { text: 'Uncaught' },
      };
    };
    const page = await w.engine.call('page.login_fields', { target_id: CODE_PAGE });
    assert.equal(page.signals.observation_incomplete, true);
    assert.deepEqual(page.fields, []);
    assert.equal(page.signals.code_only, undefined);
  });

  test('the sole transparent Neon OTP field is eligible for the bound fill and submit', async () => {
    const target = w.fake.targets.get(CODE_PAGE);
    const original = target.nodes;
    const otp = { ...original.get(30), attributes: ['type', 'text', 'name', 'otp', 'autocomplete', 'one-time-code',
      'inputmode', 'numeric'], state: { ...original.get(30).state, visible: false, transparentOtp: true, method: 'post' } };
    const params = at({ transparent_otp: true });
    const look = () => w.engine.call('page.login_fields', { target_id: CODE_PAGE });
    try {
      target.nodes = new Map([[30, otp]]);
      const page = await look();
      assert.equal(page.signals.code_only, 30);
      assert.equal(page.fields[0].visible, true);
      assert.equal(page.fields[0].transparent_otp, true);
      const unbound = await w.engine.rpc('page.fill_secret', at({ value: CODE_SECRET }));
      assert.equal(unbound.error.data.refusal, 'hidden');
      assert.equal((await w.engine.call('page.fill_secret', { ...params, value: CODE_SECRET })).filled, true);
      assert.equal((await w.engine.call('page.submit', params)).submitted, true);
      assert.equal(target.submitted.length, 1);

      for (const type of ['text', 'password']) {
        target.nodes.set(31, { ...original.get(31), state: { ...original.get(31).state, visible: false, type } });
        assert.equal((await look()).signals.code_only, undefined, 'a second transparent input disqualifies the exception');
        const fill = await w.engine.rpc('page.fill_secret', { ...params, value: CODE_SECRET });
        assert.equal(fill.error.data.refusal, 'hidden');
        const submit = await w.engine.rpc('page.submit', params);
        assert.equal(submit.error.data.refusal, 'hidden');
        target.nodes.delete(31);
      }
      target.nodes.set(30, { ...otp, state: { ...otp.state, type: 'password', transparentOtp: false } });
      assert.equal((await look()).signals.code_only, undefined);
      assert.equal((await w.engine.rpc('page.fill_secret', { ...params, value: CODE_SECRET })).error.data.refusal, 'hidden');
      assert.equal(target.submitted.length, 1);
    } finally {
      target.nodes = original;
    }
  });

  test('signals add up across frames, and a page without any are all false', async () => {
    const r = await w.engine.call('page.login_fields', { target_id: PAGE });
    assert.deepEqual(r.signals, { error_count: 0, captcha: false, passkey: false, device_approval: false, signed_in: false, ready: true });
    assert.deepEqual(r.frame_signals.map(f => f.frame_id), [PAGE, SAME, OOPIF]);
    w.fake.targets.get(PAGE).signals = { [SAME]: { error_count: 2 } };
    w.fake.targets.get(OOPIF).signals = { [OOPIF]: { error_count: 1, captcha: true } };
    const again = await w.engine.call('page.login_fields', { target_id: PAGE });
    assert.equal(again.signals.error_count, 3);
    assert.equal(again.signals.captcha, true);
    delete w.fake.targets.get(PAGE).signals;
    delete w.fake.targets.get(OOPIF).signals;
  });

  test('a code fills tel and number fields exactly, leading zero included', async () => {
    await w.engine.call('page.fill_secret', at({ backend_node_id: 31, value: CODE_SECRET }));
    assert.equal(w.fake.targets.get(CODE_PAGE).nodes.get(31).value, CODE_SECRET);
    await w.engine.call('page.fill_secret', at({ backend_node_id: 35, value: CODE_SECRET }));
    assert.equal(w.fake.targets.get(CODE_PAGE).nodes.get(35).value, CODE_SECRET);
  });

  test('a field that keeps only part of the value is emptied before not_filled', async () => {
    const node = w.fake.targets.get(CODE_PAGE).nodes.get(31);
    node.state.truncateTo = 3;                    // a maxlength shorter than the value
    try {
      const r = await w.engine.rpc('page.fill_secret', at({ backend_node_id: 31, value: CODE_SECRET }));
      assert.deepEqual(r.error.data, { refusal: 'not_filled' });
      assert.equal(node.value, '', 'the start of the value is not left in the page');
      // A field that will not let go of it: still not_filled, and the value stays held for redaction.
      node.state.keepsValue = true;
      const kept = await w.engine.rpc('page.fill_secret', at({ backend_node_id: 31, value: CODE_SECRET }));
      assert.deepEqual(kept.error.data, { refusal: 'not_filled' });
      assert.ok(!(w.engine.stdout + w.engine.stderr).includes(CODE_SECRET));
    } finally {
      delete node.state.truncateTo;
      delete node.state.keepsValue;
      node.value = '';
    }
  });

  test('page.submit presses Enter in the focused field, or activates the form\'s own submit control', async () => {
    const r = await w.engine.call('page.submit', at());
    assert.deepEqual(r, { submitted: true, method: 'enter' });
    assert.deepEqual(w.fake.targets.get(CODE_PAGE).submitted, [{ method: 'enter', focused: 30 }]);
    const keys = w.fake.sent('Input.dispatchKeyEvent').slice(-2);
    assert.deepEqual(keys.map(k => [k.params.type, k.params.key]), [['keyDown', 'Enter'], ['keyUp', 'Enter']]);
    assert.equal(w.fake.sessions.get(keys[0].sessionId), undefined, 'its sessions were detached');
    const c = await w.engine.call('page.submit', at({ method: 'control' }));
    assert.deepEqual(c, { submitted: true, method: 'control' });
    assert.deepEqual(w.fake.targets.get(CODE_PAGE).submitted.at(-1), { method: 'control', node: 30 });
    // CE's guard stopped a GET submission of the form: said, as get_stopped (VIEWER2-1).
    const field = w.fake.targets.get(CODE_PAGE).nodes.get(30);
    field.state.getStopped = true;
    try {
      assert.deepEqual(await w.engine.call('page.submit', at()), { submitted: true, method: 'enter', get_stopped: true });
      assert.deepEqual(await w.engine.call('page.submit', at({ method: 'control' })),
                       { submitted: true, method: 'control', get_stopped: true });
    } finally { delete field.state.getStopped; }
    // In an out-of-process frame, focus goes to the frame's field and the key to the page.
    await w.engine.call('page.submit', { target_id: PAGE, frame_id: OOPIF, backend_node_id: 20, expected_origin: 'http://localhost:9', loader_id: 'L-OOPIF' });
    assert.deepEqual(w.fake.targets.get(PAGE).submitted, [{ method: 'enter', focused: 20 }]);
  });

  test('a background tab is submitted with its form\'s own control: Chromium drops its key events', async () => {
    const page = w.fake.targets.get(CODE_PAGE);
    page.background = true;
    try {
      const keys = w.fake.sent('Input.dispatchKeyEvent').length;
      assert.deepEqual(await w.engine.call('page.submit', at()), { submitted: true, method: 'control' });
      assert.deepEqual(page.submitted, [{ method: 'control', node: 30 }]);
      // Without a control nothing is sent: a key there would be lost and look like a page that did nothing.
      const r = await w.engine.rpc('page.submit', at({ backend_node_id: 35 }));
      assert.deepEqual(r.error.data, { refusal: 'background_tab' });
      assert.equal(w.fake.sent('Input.dispatchKeyEvent').length, keys, 'no key was sent');
      // An explicit method is kept: enter presses Enter anyway, control says what is missing.
      assert.deepEqual(await w.engine.call('page.submit', at({ method: 'enter' })), { submitted: true, method: 'enter' });
      assert.deepEqual((await w.engine.rpc('page.submit', at({ backend_node_id: 35, method: 'control' }))).error.data, { refusal: 'no_submit_control' });
    } finally {
      page.background = false;
    }
  });

  test('page.submit refuses what a fill would refuse, and a form without a submit control', async () => {
    const refusedWith = async (params, code) => {
      const before = w.fake.sent('Input.dispatchKeyEvent').length;
      const r = await w.engine.rpc('page.submit', params);
      assert.deepEqual(r.error && r.error.data, { refusal: code }, code);
      assert.equal(w.fake.sent('Input.dispatchKeyEvent').length, before, 'no key was sent');
    };
    await refusedWith(at({ loader_id: 'L-OLD' }), 'navigated');
    await refusedWith(at({ expected_origin: 'http://localhost:9' }), 'origin_mismatch');
    await refusedWith(at({ backend_node_id: 36 }), 'not_an_input');
    await refusedWith(at({ target_id: 'GONE' }), 'target_gone');
    await refusedWith(at({ backend_node_id: 35, method: 'control' }), 'no_submit_control');
    await refusedWith(at({ backend_node_id: 37, method: 'control' }), 'no_form');
    w.fake.hooks['DOM.focus'] = (p, { target }) => { target.frames[0].loaderId = 'L-2FA-NEXT'; };
    await refusedWith(at(), 'navigated');
    delete w.fake.hooks['DOM.focus'];
    w.fake.targets.get(CODE_PAGE).frames[0].loaderId = 'L-2FA';
    assert.equal((await w.engine.rpc('page.submit', at({ method: 'click' }))).error.code, -32602);
    // A failure after the key went out is still a submission that may have happened.
    w.fake.hooks['Input.dispatchKeyEvent'] = () => { throw Object.assign(new Error('Target closed'), { code: -32000 }); };
    const r = await w.engine.call('page.submit', at());
    assert.equal(r.submitted, true);
  });

  test('page.clear_field empties a field after the same checks, and says when it could not', async () => {
    const node = w.fake.targets.get(CODE_PAGE).nodes.get(31);
    await w.engine.call('page.fill_secret', at({ backend_node_id: 31, value: CODE_SECRET }));
    assert.deepEqual(await w.engine.call('page.clear_field', at({ backend_node_id: 31 })), { cleared: true });
    assert.equal(node.value, '');
    assert.deepEqual((await w.engine.rpc('page.clear_field', at({ backend_node_id: 31, loader_id: 'L-X' }))).error.data, { refusal: 'navigated' });
    await w.engine.call('page.fill_secret', at({ backend_node_id: 38, value: CODE_SECRET }));
    assert.deepEqual((await w.engine.rpc('page.clear_field', at({ backend_node_id: 38 }))).error.data, { refusal: 'not_cleared' });
    const all = w.engine.stdout + w.engine.stderr;
    assert.ok(!all.includes(CODE_SECRET), 'no code in the engine output');
  });

  test('cleanup after a lost fill waits for insertion and clears only the bound code field', async () => {
    const target = w.fake.targets.get(CODE_PAGE);
    const node = target.nodes.get(30);
    const writes = w.fake.sent('Input.insertText').length;
    w.fake.hooks['Input.insertText'] = () => ({ __noReply: true });
    // Simulate a controller that dropped its fill response while Chromium still has the command.
    w.engine.send(JSON.stringify({ jsonrpc: '2.0', id: 'lost-fill', method: 'page.fill_secret',
      params: at({ value: CODE_SECRET }) }));
    await until(() => w.fake.sent('Input.insertText').length > writes);
    const insert = w.fake.sent('Input.insertText').at(-1);

    const clear = w.engine.call('page.clear_field', at());
    try {
      assert.equal((await w.engine.rpc('page.clear_field', at({ loader_id: 'L-OLD' }))).error.data.refusal, 'navigated');
      assert.equal((await w.engine.rpc('page.clear_field', at({ expected_origin: 'http://localhost:9' }))).error.data.refusal, 'origin_mismatch');
      assert.equal((await w.engine.rpc('page.fill_secret', at({ value: CODE_SECRET }), 1000)).error.data.refusal, 'field_busy');
      w.fake.hooks['Network.getRequestPostData'] = () => ({ postData: CODE_SECRET });
      const echo = await w.engine.call('cdp.send', {
        target: CODE_PAGE, method: 'Network.getRequestPostData', params: { requestId: 'echo' },
      });
      assert.equal(echo.result.postData, '[REDACTED]');
    } finally {
      node.value = CODE_SECRET;
      node.state.disabled = true;
      w.fake._reply(JSON.parse(insert.raw).id, insert.sessionId, {});
      try { await clear; } finally { node.state.disabled = false; }
    }
    assert.equal(node.value, '');
    assert.equal(w.fake.sent('Input.insertText').length, writes + 1);
    assert.deepEqual(target.submitted, []);
    assert.ok(!(w.engine.stdout + w.engine.stderr).includes(CODE_SECRET));
  });

  test('queued cleanup preserves the replacement document after navigation', async () => {
    const target = w.fake.targets.get(CODE_PAGE);
    const original = target.nodes.get(30);
    const node = { ...original, value: 'replacement' };
    const writes = w.fake.sent('Input.insertText').length;
    w.fake.hooks['Input.insertText'] = () => ({ __noReply: true });
    const fill = w.engine.rpc('page.fill_secret', at({ value: CODE_SECRET }));
    await until(() => w.fake.sent('Input.insertText').length > writes);
    const insert = w.fake.sent('Input.insertText').at(-1);
    const clear = w.engine.rpc('page.clear_field', at());
    await w.engine.call('page.observe', { target_id: CODE_PAGE });
    target.frames[0].loaderId = 'L-NEXT';
    target.nodes.set(30, node);
    try {
      original.value = CODE_SECRET;
      w.fake._reply(JSON.parse(insert.raw).id, insert.sessionId, {});
      await fill;
      assert.equal((await clear).error.data.refusal, 'navigated');
      assert.equal(node.value, 'replacement');
    } finally {
      target.frames[0].loaderId = 'L-2FA';
      target.nodes.set(30, original);
    }
  });

  test('cleanup fences a pending fill that has not sent the insertion', async () => {
    const node = w.fake.targets.get(CODE_PAGE).nodes.get(30);
    node.value = 'existing';
    const writes = w.fake.sent('Input.insertText').length;
    const guards = () => w.fake.sent('Runtime.callFunctionOn').filter(call => call.params.functionDeclaration.includes('/*ce:guard*/'));
    const before = guards().length;
    w.fake.hooks['Runtime.callFunctionOn'] = p => {
      if (p.functionDeclaration.includes('/*ce:guard*/')) return { __noReply: true };
    };
    const fill = w.engine.rpc('page.fill_secret', at({ value: CODE_SECRET }));
    await until(() => guards().length > before);
    const guard = guards().at(-1);
    const clear = w.engine.rpc('page.clear_field', at());
    try {
      assert.equal((await w.engine.rpc('page.fill_secret', at({ value: CODE_SECRET }))).error.data.refusal, 'field_busy');
    } finally {
      w.fake._reply(JSON.parse(guard.raw).id, guard.sessionId, { result: { type: 'boolean', value: true } });
    }
    assert.equal((await fill).error.data.refusal, 'fill_cancelled');
    assert.equal((await clear).error.data.refusal, 'not_cleared');
    assert.equal(node.value, 'existing');
    assert.equal(w.fake.sent('Input.insertText').length, writes);
  });
});

test('the Chromium insertion reply deadline lets queued cleanup clear an attempted fill', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  let value = '';
  const inserted = Promise.withResolvers();
  const reply = Promise.withResolvers();
  const frame = { id: CODE_PAGE, securityOrigin: at().expected_origin, loaderId: at().loader_id };
  const responses = {
    'Page.getFrameTree': { frameTree: { frame } },
    'Page.createIsolatedWorld': { executionContextId: 1 },
    'DOM.resolveNode': { object: { objectId: 'input' } },
    'DOM.describeNode': { node: { nodeName: 'INPUT' } },
  };
  const raw = new EventEmitter();
  raw._send = async (method, params) => {
    if (method === 'Input.insertText') {
      value = params.text;
      inserted.resolve();
      return reply.promise;
    }
    if (method === 'Runtime.callFunctionOn') {
      const fn = params.functionDeclaration;
      if (fn.includes('/*ce:state*/'))
        return { result: { value: { connected: true, sameDocument: true, tag: 'INPUT', type: 'text', visible: true } } };
      if (fn.includes('/*ce:select*/')) return { result: { value: { focused: true } } };
      if (fn.includes('/*ce:clear*/')) {
        value = '';
        return { result: { value: { empty: true } } };
      }
    }
    return responses[method] || {};
  };
  const holds = [];
  const pages = new Pages({
    control: { attachChild: async () => new Session({ sessions: new Set() }, raw, CODE_PAGE, 'test'),
      send: async () => ({ targetInfos: [] }) },
    isTarget: async () => ({ type: 'page' }), captureActive: () => false,
    onFilled: (_target, release) => holds.push(release), diag: () => {},
  });
  const fill = pages.fill_secret(at({ value: CODE_SECRET })).catch(e => e);
  await inserted.promise;
  const clear = pages.clear_field(at());
  try {
    t.mock.timers.tick(20 * 60 * 1000 - 1);
    await new Promise(setImmediate);
    assert.equal(value, CODE_SECRET);
    t.mock.timers.tick(1);
    await new Promise(setImmediate);
    assert.equal(value, '');
    assert.equal((await fill).data.reason, 'fill_failed');
    assert.deepEqual(await clear, { cleared: true });
    assert.equal(holds.length, 1);
  } finally {
    reply.resolve({});
    await Promise.allSettled([fill, clear]);
    for (const release of holds) release();
  }
});

describe('page.typed_password (DELTAA-4)', () => {
  let w;
  beforeEach(async () => { if (w) await w.close(); w = await startWorld({ pages: loginWorld() }); });
  after(async () => { if (w) await w.close(); });

  test('a yes or no per tab, in every frame, never the value', async () => {
    assert.deepEqual(await w.engine.call('page.typed_password', { target_id: PAGE }), { target_id: PAGE, loader_id: 'L-MAIN', typed: false });
    // The owner typed a password in the out-of-process frame, then in a same-process one.
    w.fake.targets.get(OOPIF).nodes.get(20).value = SECRET;
    assert.equal((await w.engine.call('page.typed_password', { target_id: PAGE })).typed, true);
    w.fake.targets.get(OOPIF).nodes.get(20).value = '';
    w.fake.targets.get(PAGE).nodes.get(16).value = SECRET;
    assert.equal((await w.engine.call('page.typed_password', { target_id: PAGE })).typed, true);
    w.fake.targets.get(PAGE).nodes.get(16).value = '';
    // A value in a field that is no password field is not one.
    w.fake.targets.get(PAGE).nodes.get(10).value = 'someone@example.test';
    assert.equal((await w.engine.call('page.typed_password', { target_id: PAGE })).typed, false);
    // A password shown with a "show password" button (now type=text) still says what it is.
    const page = w.fake.targets.get(PAGE);
    for (const [attributes, state] of [[['type', 'text', 'name', 'pw', 'autocomplete', 'current-password'], {}],
      [['type', 'text', 'name', 'login-password'], {}], [['type', 'text', 'id', 'pwd1'], {}], [['type', 'text', 'name', 'x'], { masked: true }],
      [['type', 'text', 'id', 'pw'], {}], [['type', 'text', 'name', 'user_pw'], {}]]) {
      page.nodes.set(40, { backendNodeId: 40, frameId: PAGE, nodeName: 'INPUT', attributes, value: SECRET,
        state: { type: 'text', visible: true, disabled: false, readOnly: false, connected: true, ...state } });
      assert.equal((await w.engine.call('page.typed_password', { target_id: PAGE })).typed, true, JSON.stringify(attributes));
    }
    page.nodes.delete(40);
    assert.ok(!w.engine.output().includes(SECRET), 'the value never reaches the engine');
    assert.equal((await w.engine.rpc('page.typed_password', { target_id: 'NOPE' })).error.data.refusal, 'target_gone');
    assert.equal((await w.engine.rpc('page.typed_password', { target_id: OOPIF })).error.data.refusal, 'not_a_page');
  });

  test('a frame that cannot be looked at counts as one that holds a password', async () => {
    w.fake.hooks['Page.createIsolatedWorld'] = (p) => { if (p.frameId === SAME) throw Object.assign(new Error('gone'), { code: -32000 }); };
    assert.equal((await w.engine.call('page.typed_password', { target_id: PAGE })).typed, true);
    delete w.fake.hooks['Page.createIsolatedWorld'];
    w.fake.hooks['Target.attachToTarget'] = (p) => { if (p.targetId === OOPIF) throw Object.assign(new Error('no'), { code: -32000 }); };
    assert.equal((await w.engine.call('page.typed_password', { target_id: PAGE })).typed, true);
  });
});

describe('the form method of a login field (DELTAB-4)', () => {
  test('page.login_fields says when a field\'s form sends it in the URL (GET)', async () => {
    const world = loginWorld();
    world[0].nodes.find(n => n.backendNodeId === 11).state.method = 'get';
    world[0].nodes.find(n => n.backendNodeId === 10).state.method = 'post';
    world[0].nodes.find(n => n.backendNodeId === 21).state.method = 'not-a-method';
    const w = await startWorld({ pages: world });
    try {
      const fields = Object.fromEntries((await w.engine.call('page.login_fields', { target_id: PAGE })).fields.map(f => [f.backend_node_id, f.form_method]));
      assert.equal(fields[11], 'get');
      assert.equal(fields[10], 'post');
      assert.equal(fields[21], null);
      assert.equal(fields[16], null);
    } finally { await w.close(); }
  });

  test('a form that names no method is unset only when the page shows a submit handler for it; its target is said (FINALB-8, -9, VIEWER2-1)', async () => {
    const world = loginWorld();
    const node = id => world[0].nodes.find(n => n.backendNodeId === id);
    Object.assign(node(11).state, { method: 'unset', target: 'other', submitListener: true, form: 1 });
    Object.assign(node(10).state, { method: 'unset', target: '_blank', form: 2 });     // no handler: sent by GET
    node(21).state.target = 'result';
    const w = await startWorld({ pages: world });
    try {
      const fields = Object.fromEntries((await w.engine.call('page.login_fields', { target_id: PAGE })).fields
        .map(f => [f.backend_node_id, [f.form_method, f.form_target]]));
      assert.deepEqual(fields[11], ['unset', 'other']);
      assert.deepEqual(fields[10], ['get', '_blank']);
      assert.deepEqual(fields[21], [null, null], 'only the words the engine itself writes');
      assert.ok(w.fake.sent('DOMDebugger.getEventListeners').length >= 2, 'the page\'s handlers were looked for');
    } finally { await w.close(); }
  });
});
