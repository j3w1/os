'use strict';
// content.js itself, loaded into a small fake page (no browser): what it reports to the service worker
// after a login's submission. The live browser test is tests/test_browser_native.py (OM_LIVE_TESTS=1).
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const F = require('../lib/fields.js');
const C = require('../lib/common.js');
const W = require('../lib/offers.js');

const SOURCE = fs.readFileSync(path.join(__dirname, '..', 'content.js'), 'utf8');

// ---------- a fake page ----------

class Element {
  constructor(attrs) {
    this.attrs = Object.assign({}, attrs || {});
    this.shown = true;
    this.isConnected = true;
    this.labels = [];
    this.form = null;
    this.textContent = '';
    this.parentElement = null;
  }
  getAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attrs, name) ? String(this.attrs[name]) : null; }
  get id() { return this.attrs.id || ''; }
  get src() { return this.attrs.src || ''; }
  checkVisibility() { return this.shown; }
  getBoundingClientRect() {
    return this.shown ? { width: 200, height: 24, left: 10, right: 210, top: 10, bottom: 34 } : { width: 0, height: 0, left: 0, right: 0, top: 0, bottom: 0 };
  }
  getRootNode() { return this.page.document; }
  querySelectorAll() { return []; }
  closest() { return null; }
  focus() {}
  dispatchEvent() { return true; }
}

class HTMLInputElement extends Element {
  get type() { return String(this.attrs.type || 'text').toLowerCase(); }
  get maxLength() { return Object.prototype.hasOwnProperty.call(this.attrs, 'maxlength') ? Number(this.attrs.maxlength) : -1; }
  get disabled() { return false; }
  get readOnly() { return false; }
  get value() { return this._value || ''; }
  set value(v) { this._value = String(v); }
}

class HTMLFormElement extends Element {
  get elements() { return this.inputs; }
}

class HTMLButtonElement extends Element {}

function page() {
  const listeners = { document: {}, window: {} };
  const sent = [];
  let onMessage = null;
  const p = { inputs: [], frames: [], text: '', sent, listeners };
  const body = new Element();
  body.page = p;
  Object.defineProperty(body, 'innerText', { get: () => p.text });
  const document = {
    readyState: 'complete', body, documentElement: { scrollWidth: 1280 }, activeElement: null,
    querySelectorAll(sel) {
      if (sel === 'input') return p.inputs.filter((x) => x.isConnected);
      if (sel === 'iframe') return p.frames;
      return [];
    },
    addEventListener(type, fn) { (listeners.document[type] = listeners.document[type] || []).push(fn); },
  };
  p.document = document;
  const window = {
    innerWidth: 1280, innerHeight: 800, scrollY: 0,
    addEventListener(type, fn) { (listeners.window[type] = listeners.window[type] || []).push(fn); },
  };
  window.top = window;
  const chrome = {
    runtime: {
      id: 'ext',
      sendMessage(msg) { sent.push(msg); return Promise.resolve({ ok: true }); },
      onMessage: { addListener(fn) { onMessage = fn; } },
    },
  };
  const context = { document, window, chrome, location: { href: 'https://a.example/login' }, URL, Element, HTMLInputElement,
                    HTMLFormElement, HTMLButtonElement, InputEvent: class {}, Event: class {}, CEPMFields: F, CEPMCommon: C,
                    setTimeout, clearTimeout, setInterval, clearInterval };
  vm.createContext(context);
  vm.runInContext(SOURCE, context);
  p.input = (attrs) => {
    const el = new HTMLInputElement(attrs);
    el.page = p;
    p.inputs.push(el);
    return el;
  };
  p.frame = (src) => {
    const el = new Element({ src });
    el.page = p;
    p.frames.push(el);
    return el;
  };
  // What the content script answers the worker's probe (after the page settled).
  // (A plain copy: the answer is an object of the page's own realm.)
  p.probe = () => new Promise((resolve) => {
    assert.equal(onMessage({ type: 'probe' }, { id: 'ext' }, (r) => resolve(JSON.parse(JSON.stringify(r)))), true);
  });
  p.emit = (target, type, event) => {
    for (const fn of listeners[target][type] || []) fn(event);
  };
  p.close = () => p.emit('window', 'pagehide', {});
  return p;
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// ---------- after a navigation: the worker asks the new document ----------

test('a one-time-code page reports its challenge, and the watch does not call it a success (PM-5)', async () => {
  const p = page();
  p.input({ type: 'text', name: 'otp', autocomplete: 'one-time-code', inputmode: 'numeric' });
  p.text = 'Enter the code we sent to your phone.';
  const state = await p.probe();
  assert.deepEqual(state, { login_form: false, error: false, challenge: 'code' });
  let w = W.newWatch({ id: 'w', tabId: 1, frameId: 0, frame_origin: 'https://a.example', now: 0 });
  w = W.step(w, { type: 'created', offer_id: 'o', expires_in: 300 }, 1).watch;
  w = W.step(w, { type: 'committed', frameId: 0 }, 2).watch;
  const out = W.step(w, Object.assign({ type: 'page_state' }, state), 3);
  assert.equal(out.watch.outcome, null, 'a pending code is not a login');
  assert.deepEqual(out.actions, [{ do: 'probe', frameId: 0, delay: W.CHALLENGE_POLL_MS }]);
  p.close();
});

test('every kind of challenge is seen: plain code fields, code boxes, CAPTCHAs, passkeys, device approvals', async () => {
  const cases = [
    [(p) => p.input({ type: 'text', name: 'verification_code' }), 'code'],
    [(p) => p.input({ type: 'tel', inputmode: 'numeric', maxlength: '6', 'aria-label': 'Code' }), 'code'],
    [(p) => { for (let i = 0; i < 6; i++) p.input({ type: 'text', maxlength: '1' }); }, 'code'],
    [(p) => p.frame('https://www.google.com/recaptcha/api2/anchor?k=x'), 'captcha'],
    [(p) => { p.text = 'Use your security key to continue'; }, 'passkey'],
    [(p) => { p.text = 'Check your phone and tap Yes to approve this sign-in'; }, 'device_approval'],
    [(p) => { p.input({ type: 'text', name: 'zipcode' }); p.text = 'Welcome back! Your dashboard.'; }, null],
  ];
  for (const [build, want] of cases) {
    const p = page();
    build(p);
    assert.equal((await p.probe()).challenge, want, String(build));
    p.close();
  }
  // A hidden code field is no challenge.
  const p = page();
  p.input({ type: 'text', autocomplete: 'one-time-code' }).shown = false;
  assert.equal((await p.probe()).challenge, null);
  p.close();
});

// ---------- the same document: a single-page app swaps the form for a code step ----------

test('a form that gives way to a code step in the same document is no success until the step is gone (PM-5)', async () => {
  const p = page();
  const form = new HTMLFormElement({ method: 'post', action: '/login' });
  form.page = p;
  const user = p.input({ type: 'email', name: 'username', autocomplete: 'username' });
  const pass = p.input({ type: 'password', name: 'password', autocomplete: 'current-password' });
  form.inputs = [user, pass];
  user.form = pass.form = form;
  user.value = 'demo@example.test';
  pass.value = 'Typed-Synthetic-Pass-1';
  p.emit('document', 'input', { isTrusted: true, target: pass, composedPath: () => [pass] });
  p.emit('document', 'submit', { target: form });
  assert.equal(p.sent.length, 1);
  assert.equal(p.sent[0].type, 'submitted');
  // The SPA hides the form and shows a code field where it was.
  user.shown = pass.shown = false;
  const code = p.input({ type: 'text', name: 'otp', autocomplete: 'one-time-code' });
  await sleep(2200);
  const signals = () => p.sent.filter((m) => m.type === 'signal').map((m) => m.kind);
  assert.deepEqual(signals(), ['challenge'], 'a challenge, never form_gone, while the code step shows');
  // The code is accepted: the step goes away too, and only then (after FORM_GONE_MS) is the form gone.
  code.shown = false;
  await sleep(4700);
  assert.deepEqual(signals(), ['challenge', 'form_gone']);
  // The worker's machine: a success that names the passed challenge.
  let w = W.newWatch({ id: 'w', tabId: 1, frameId: 0, frame_origin: 'https://a.example', now: 0 });
  w = W.step(w, { type: 'created', offer_id: 'o', expires_in: 300 }, 1).watch;
  w = W.step(w, { type: 'challenge', kind: 'code' }, 2).watch;
  assert.deepEqual(W.step(w, { type: 'form_gone' }, 3).actions, [{ do: 'report', outcome: 'success', signal: 'challenge_passed' }]);
  p.close();
});

test('a form that simply goes away (no challenge) is still reported as gone', async () => {
  const p = page();
  const form = new HTMLFormElement({ method: 'post', action: '/login' });
  form.page = p;
  const user = p.input({ type: 'email', name: 'username', autocomplete: 'username' });
  const pass = p.input({ type: 'password', name: 'password', autocomplete: 'current-password' });
  form.inputs = [user, pass];
  user.form = pass.form = form;
  pass.value = 'Typed-Synthetic-Pass-2';
  p.emit('document', 'input', { isTrusted: true, target: pass, composedPath: () => [pass] });
  p.emit('document', 'submit', { target: form });
  user.shown = pass.shown = false;
  p.text = 'Welcome back';
  await sleep(4700);
  assert.deepEqual(p.sent.filter((m) => m.type === 'signal').map((m) => m.kind), ['form_gone']);
  p.close();
});

test('a spinner between the form and the code step is not the form gone (PM-5)', async () => {
  const p = page();
  const form = new HTMLFormElement({ method: 'post', action: '/login' });
  form.page = p;
  const user = p.input({ type: 'email', name: 'username', autocomplete: 'username' });
  const pass = p.input({ type: 'password', name: 'password', autocomplete: 'current-password' });
  form.inputs = [user, pass];
  user.form = pass.form = form;
  pass.value = 'Typed-Synthetic-Pass-3';
  p.emit('document', 'input', { isTrusted: true, target: pass, composedPath: () => [pass] });
  p.emit('document', 'submit', { target: form });
  user.shown = pass.shown = false;
  p.text = 'Loading…';
  await sleep(1700);
  p.text = 'Enter the code from your authenticator app';
  p.input({ type: 'text', name: 'otp', inputmode: 'numeric', maxlength: '6' });
  await sleep(900);
  assert.deepEqual(p.sent.filter((m) => m.type === 'signal').map((m) => m.kind), ['challenge']);
  p.close();
});

// ---------- the extension fills nothing (the owner's redesign) ----------

test('a login field getting focus or a click asks the worker for nothing: no chooser, no accounts, no value', async () => {
  const p = page();
  const form = new HTMLFormElement({ method: 'post', action: '/login' });
  form.page = p;
  const user = p.input({ type: 'email', name: 'username', autocomplete: 'username' });
  const pass = p.input({ type: 'password', name: 'password', autocomplete: 'current-password' });
  form.inputs = [user, pass];
  user.form = pass.form = form;
  assert.equal(p.listeners.document.focusin, undefined, 'nothing listens for a field getting focus');
  for (const field of [user, pass]) {
    p.emit('document', 'click', { isTrusted: true, target: field, composedPath: () => [field] });
    p.emit('window', 'keydown', { isTrusted: true, key: 'ArrowDown', target: field, composedPath: () => [field] });
  }
  await sleep(50);
  assert.deepEqual(p.sent, []);
  assert.doesNotMatch(SOURCE, /type: '(accounts|fill|fill_open|fill_close|confirm)'/);
  p.close();
});
