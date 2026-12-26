'use strict';
// pages.js FN_DESCRIBE's method/target and FN_SIGNALS's error logic, run on a small DOM of their own: the page functions, not
// the engine's mapping of its answer (pages.test.js), and not only in Chromium (LiveEngineTests).

const { describe, test } = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const { FN_DESCRIBE } = require('../lib/pages');

// The DOM the function reads, read the way it reads it: through the prototypes, so a form's named input or a named
// form (own properties here) cannot change what it sees.
const DOM = `
class Node { getRootNode() { let n = this; while (n.parent) n = n.parent; return n instanceof ShadowRoot ? n : document; } }
Object.defineProperty(Node.prototype, 'parentNode', { get() { return this.parent || null; } });
Object.defineProperty(Node.prototype, 'nodeType', { get() { return this instanceof ShadowRoot ? 11 : 1; } });
class ShadowRoot extends Node { constructor(host) { super(); this.host = host; } }
class Element extends Node {
  constructor(attrs) { super(); this.attrs = { ...attrs }; this.isConnected = true; }
  matches() { return this.attrs.role === 'dialog'; }
  get assignedSlot() { return this.slotted || null; }
  getBoundingClientRect() {
    const { width = 10, height = 10, left = 0, top = 0 } = this.attrs;
    return { width, height, left, top, right: left + width, bottom: top + height };
  }
  checkVisibility({ checkOpacity }) {
    const { display, visibility, opacity } = getComputedStyle(this);
    return display !== 'none' && visibility === 'visible' && (!checkOpacity || opacity !== '0');
  }
}
Element.prototype.hasAttribute = function (n) { return Object.prototype.hasOwnProperty.call(this.attrs, n); };
Element.prototype.getAttribute = function (n) { return this.hasAttribute(n) ? String(this.attrs[n]) : null; };
const methodOf = v => ['post', 'dialog'].includes(String(v || '').toLowerCase()) ? String(v).toLowerCase() : 'get';
class HTMLInputElement extends Element {
  get tagName() { return 'INPUT'; }
  get type() { return (this.getAttribute('type') || 'text').toLowerCase(); }
  get formMethod() { return methodOf(this.getAttribute('formmethod')); }
  get formTarget() { return this.getAttribute('formtarget') || ''; }
  get formAction() { return this.getAttribute('formaction') || document.baseURI; }
  get disabled() { return false; }
  get readOnly() { return false; }
  get maxLength() { return -1; }
}
class HTMLButtonElement extends HTMLInputElement {}
class HTMLFormElement extends Element {}
Object.defineProperty(HTMLFormElement.prototype, 'method', { get() { return methodOf(this.getAttribute('method')); } });
Object.defineProperty(HTMLFormElement.prototype, 'target', { get() { return this.getAttribute('target') || ''; } });
Object.defineProperty(HTMLFormElement.prototype, 'action', { get() { return this.getAttribute('action') || document.baseURI; } });
Object.defineProperty(HTMLFormElement.prototype, 'elements', { get() {
  return this.controls.filter(c => !(c instanceof HTMLInputElement && c.type === 'image'));   // as HTML's form.elements
} });
class Document {}
Object.defineProperty(Document.prototype, 'forms', { get() { return this.formList; } });
Element.prototype.querySelectorAll = function () { return this.fields || []; };
Document.prototype.querySelectorAll = function (selector) {
  if (selector === 'input[type=image]') return this.inputs.filter(i => i.type === 'image');
  if (selector === 'base[target]') return this.bases.filter(b => b.hasAttribute('target'));
  throw new Error('selector not modelled: ' + selector);
};
const getComputedStyle = el => ({
  visibility: el.attrs.visibility || 'visible', display: el.attrs.display || 'block', opacity: el.attrs.opacity || '1',
});
const window = { innerWidth: 1280, innerHeight: 800 };
const document = new Document();
document.baseURI = 'https://login.example.test/step';
const location = { origin: 'https://login.example.test' };
document.formList = []; document.inputs = []; document.bases = [];
const html = new Element({ width: 1280, height: 800 });
function form(attrs, ...controls) {
  const f = new HTMLFormElement(attrs);
  f.controls = controls;
  for (const c of controls) { c.form = f; document.inputs.push(c); }
  document.formList.push(f);
  return f;
}
function input(attrs) { return new HTMLInputElement(attrs); }
function button(attrs) { return new HTMLButtonElement(attrs); }
`;

function page(build, keys = ['method', 'target']) {
  const context = vm.createContext({ URL });
  vm.runInContext(DOM + 'globalThis.__page = (' + build + ')();', context);
  const fn = vm.runInContext('(' + FN_DESCRIBE + ')', context);
  // As plain values: the page's arrays and objects belong to its own realm.
  return JSON.parse(JSON.stringify(Array.from(fn.call(context.__page.fields)).map(s => keys.map(k => s[k]))));
}

describe('FN_DESCRIBE: a login form\'s method and target, as the page function reads them', () => {
  test('a 350x48 transparent OTP still has layout and explicit evidence, unlike a hidden password or tiny box', () => {
    assert.deepEqual(page(() => {
      const otp = { type: 'text', name: 'otp', autocomplete: 'one-time-code', inputmode: 'numeric',
        opacity: '0', width: 350, height: 48 };
      return { fields: [
        input(otp), input({ ...otp, autocomplete: 'off' }),
        input({ ...otp, type: 'password' }), input({ ...otp, width: 2 }),
        input({ ...otp, left: 1277 }), input({ ...otp, display: 'none' }),
        input({ ...otp, visibility: 'hidden' }), input({ ...otp, name: 'query', autocomplete: '' }),
      ] };
    }, ['visible', 'transparentOtp']), [
      [false, true], [false, true], [false, false], [false, false],
      [false, false], [false, false], [false, false], [false, false],
    ]);
  });

  test('a field says whether a dialog holds it and whether that dialog asks for a sign-in code (#1250)', () => {
    assert.deepEqual(page(() => {
      const held = (text, ...fields) => {
        const dialog = Object.assign(new Element({ role: 'dialog' }), { innerText: text, fields });
        for (const f of fields) { f.parent = dialog; f.getClientRects = () => [{}]; }
        return fields[0];
      };
      const box = () => { const i = input({}); Object.defineProperty(i, 'maxLength', { value: 1 }); return i; };
      const prompt = 'Enter the 6-digit code from your authenticator app';
      const outside = input({});
      return { fields: [
        held(prompt, input({})), held(prompt, box(), box(), box()), held('Two-factor authentication', input({}), input({ type: 'checkbox' })),
        held('Name your project', input({})), held(prompt, input({}), input({})), outside,
      ] };
    }, ['dialog', 'dialogCode']), [
      [true, true], [true, true], [true, true], [true, false], [true, false], [false, false],
    ]);
  });

  test('a dialog holds a field through slots and shadow roots, and its number is its own (#1312)', () => {
    assert.deepEqual(page(() => {
      const el = (parent, attrs = {}) => Object.assign(new Element(attrs), { parent });
      const field = (parent, slotted) => Object.assign(input({ type: 'password' }), { parent, slotted });
      const host = el(html);
      const slotted = field(host, el(el(new ShadowRoot(host), { role: 'dialog' })));
      const around = el(html, { role: 'dialog' });
      const inShadow = field(new ShadowRoot(el(around)));
      const inner = el(el(html, { role: 'dialog' }), { role: 'dialog' });
      // Moved here out of a frame: a node, but no Element of this page's realm.
      const moved = Object.assign(new Node(), { attrs: { role: 'dialog' }, parent: html });
      return { fields: [field(html), slotted, inShadow, field(inner), field(around), field(moved)] };
    }, ['dialog', 'dialogIndex']), [[false, -1], [true, 0], [true, 1], [true, 2], [true, 1], [true, 3]]);
  });

  test('code-only login requires same-origin form and submit-button actions', () => {
    assert.deepEqual(page(() => {
      const fields = [];
      for (const [action, formAction] of [
        ['/verify', ''], ['/verify', 'https://other.example.test/verify'], ['https://other.example.test/verify', ''],
      ]) {
        const code = input({ type: 'text' });
        form({ method: 'post', action }, code, button(formAction ? { formaction: formAction } : {}));
        fields.push(code);
      }
      return { fields };
    }, ['localAction']), [[true], [false], [false]]);
  });

  test('the method: GET by attribute or by a submit control, a method named, or a form that names none', () => {
    assert.deepEqual(page(() => {
      const fields = [];
      for (const [attrs, extra] of [
        [{ method: 'post' }, null],
        [{ method: 'GET' }, null],
        [{ method: 'post' }, button({ formmethod: 'get' })],
        [{ method: 'post' }, input({ type: 'image', formmethod: 'get' })],     // form.elements leaves it out
        [{}, null],                                                            // the page's handler decides (login_fields)
        [{ action: '/session' }, null],
        [{ action: ' # ' }, null],                                             // the page's own URL
        [{}, input({ type: 'image', formaction: '/y' })],
      ]) {
        const pw = input({ type: 'password' });
        form(attrs, pw, ...(extra ? [extra] : []));
        fields.push(pw);
      }
      const named = input({ type: 'password' });
      const shadowed = form({ method: 'post' }, named);
      // A named input shadows the form's own property, a named form the document's (own properties, as Chromium's).
      Object.defineProperty(shadowed, 'method', { value: input({ name: 'method' }) });
      Object.defineProperty(document, 'forms', { value: 'a form named forms' });
      fields.push(named, input({ type: 'password' }));     // the last one has no form
      return { fields };
    }), [['post', '_self'], ['get', '_self'], ['get', '_self'], ['get', '_self'], ['unset', '_self'], ['get', '_self'],
         ['unset', '_self'], ['get', '_self'], ['post', '_self'], [null, null]]);
  });

  test('a form named "forms" does not hide the document\'s forms from the form index', () => {
    assert.deepEqual(page(() => {
      const first = input({ type: 'password' }), second = input({ type: 'password' });
      form({ method: 'post' }, first);
      form({ method: 'post' }, second);
      Object.defineProperty(document, 'forms', { value: 'a form named forms' });
      return { fields: [first, second] };
    }, ['form']), [[0], [1]]);
  });

  test('the target: _self, _blank, or other for a name (untrimmed), a submit control\'s or the document\'s', () => {
    assert.deepEqual(page(() => {
      const fields = [];
      for (const [attrs, extra] of [
        [{ target: '_blank' }, null], [{ target: '_SELF' }, null], [{ target: ' _blank' }, null],
        [{ target: 'result' }, null], [{ target: '_top' }, null], [{}, button({ formtarget: 'result' })],
        [{}, input({ type: 'image', formtarget: '_parent' })], [{ target: '_blank' }, button({ formtarget: '_self' })],
      ]) {
        const pw = input({ type: 'password' });
        form({ method: 'post', ...attrs }, pw, ...(extra ? [extra] : []));
        fields.push(pw);
      }
      return { fields };
    }).map(([, t]) => t), ['_blank', '_self', 'other', 'other', 'other', 'other', 'other', '_blank']);
    assert.deepEqual(page(() => {
      const base = new Element({ target: 'result' });
      document.bases.push(base);
      const pw = input({ type: 'password' }), own = input({ type: 'password' });
      form({ method: 'post' }, pw);
      form({ method: 'post', target: '_self' }, own);
      return { fields: [pw, own] };
    }).map(([, t]) => t), ['other', '_self'], '<base target> counts for a form that names none');
  });
});

// Run the actual isolated-world function without adding a production export for a test.
const pagesPath = require.resolve('../lib/pages');
const FN_SIGNALS = vm.runInNewContext(require('node:fs').readFileSync(pagesPath, 'utf8') + '\nFN_SIGNALS;', {
  require: require('node:module').createRequire(pagesPath), module: { exports: {} },
});

function signals(elements) {
  const nodes = elements.map(({ text = '', ...attrs }) => ({
    textContent: text, isConnected: true,
    getBoundingClientRect: () => ({ width: 10, height: 10 }),
    querySelector: () => null,
    matches(selector) {
      return selector.split(',').some(s => {
        s = s.trim();
        if (s.startsWith('.')) return (attrs.class || '').split(' ').includes(s.slice(1));
        if (s === '[id*=error i]') return /error/i.test(attrs.id || '');
        if (s === '[class*=error i]') return /error/i.test(attrs.class || '');
        if (s === '[data-error]') return 'data-error' in attrs;
        const attr = s.match(/^\[([^=]+)=([^\]]+)\]$/);
        return attr && attrs[attr[1]] === attr[2];
      });
    },
    ...attrs,
  }));
  const document = { readyState: 'complete', body: { innerText: '' }, querySelectorAll(selector) {
    if (selector === 'input[aria-invalid=true], [aria-invalid=true] input')
      return nodes.filter(n => n.type && n['aria-invalid'] === 'true');
    if (selector === 'iframe' || selector === 'a, button, [role=button], [role=menuitem]') return [];
    return nodes.filter(n => n.matches(selector));
  } };
  return vm.runInNewContext('(' + FN_SIGNALS + ')()', {
    document, getComputedStyle: () => ({ visibility: 'visible', display: 'block' }),
  }).error_count;
}

describe('login error signals (#455)', () => {
  test('zero counts in English and Spanish preserve separate rejection wording', () => {
    for (const text of ['Errors: 0.', 'Failures: 0', 'Fallos: 0'])
      assert.equal(signals([{ 'aria-live': 'assertive', text }]), 0, text);
    for (const text of ['Error: 0 Access denied', 'Fallos: 0,5'])
      assert.equal(signals([{ 'aria-live': 'assertive', text }]), 1, text);
  });

  test('plural fallos reject and zero error summaries do not hide a separate rejection', () => {
    assert.equal(signals([{ 'aria-live': 'assertive', text: 'Hubo fallos' }]), 1);
    for (const text of ['Errors: 0', '0 error(s)', 'Errores: 0'])
      assert.equal(signals([{ 'aria-live': 'assertive', text }]), 0, text);
    for (const text of ['Errors: 0.5', 'Errors: 01', 'Errors: 0; login unsuccessful'])
      assert.equal(signals([{ 'aria-live': 'assertive', text }]), 1, text);
    assert.equal(signals([{ role: 'alert', text: 'Errors: 0' }]), 1);
  });

  test('bare rejection wording covers English and Spanish variants', () => {
    for (const text of ['Password no valida', 'La contraseña no es valido', 'There were failures',
      'Login unsuccessful', 'El acceso fallo', 'Falló la autenticación'])
      assert.equal(signals([{ 'aria-live': 'assertive', text }]), 1, text);
  });

  test('negated error announcements do not reject, while other failures and markers still do', () => {
    for (const text of ['No errors', '0 errors', 'There are no errors.', 'There were 0 errors',
      'No failures', '0 failures', 'Sin errores', 'No hay errores', '0 errores'])
      assert.equal(signals([{ 'aria-live': 'assertive', text }]), 0, text);
    for (const text of ['No errors, but login unsuccessful', '0 errors. Wrong password',
      'No errors in the log. There were errors during sign-in.'])
      assert.equal(signals([{ 'aria-live': 'assertive', text }]), 1, text);
    for (const marker of [{ role: 'alert' }, { class: 'error' }, { id: 'passwordError' }, { 'data-error': '' }])
      assert.equal(signals([{ ...marker, text: 'No errors' }]), 1);
    assert.equal(signals([{ type: 'password', 'aria-invalid': 'true' },
      { 'aria-live': 'assertive', text: '0 errors' }]) > 0, true);
  });

  test('a bare assertive Welcome announcement is not a rejected username', () => {
    assert.equal(signals([{ 'aria-live': 'assertive', text: 'Welcome' }]), 0);
    assert.equal(signals([{ 'aria-live': 'assertive', text: 'Te damos la bienvenida' }]), 0);
  });

  test('explicit errors and invalid inputs still reject even with a password field', () => {
    const password = { type: 'password' };
    for (const marker of [{ role: 'alert' }, { class: 'error' }, { id: 'passwordError' }, { 'data-error': '' }])
      assert.equal(signals([{ ...marker, text: 'Rejected' }, password]), 1);
    // Google's wrong-username page marks the username invalid; the announcement alone need not say "error".
    assert.equal(signals([{ type: 'email', 'aria-invalid': 'true' },
      { 'aria-live': 'assertive', text: "Couldn't find your Google Account" }, password]) > 0, true);
    for (const text of ['Wrong password', 'Invalid username', 'Try again', 'Contraseña incorrecta',
      'Usuario inválido', 'Inténtalo de nuevo'])
      assert.equal(signals([{ 'aria-live': 'assertive', text }, password]), 1, text);
  });

  test('common English and Spanish failure variants in bare announcements remain errors', () => {
    for (const text of ['Login failure', 'There were errors', 'Inicio de sesion fallido',
      'Autenticación fallida', 'Se produjeron errores'])
      assert.equal(signals([{ 'aria-live': 'assertive', text }]), 1, text);
  });
});
