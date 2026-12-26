'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const F = require('../lib/fields.js');
const FORMS = require('./fixtures/forms.json');

const field = (f) => Object.assign({ type: 'text', name: '', id: '', autocomplete: '', placeholder: '', ariaLabel: '', label: '',
                                     visible: true, disabled: false, readOnly: false }, f);

test('form fixtures classify as expected', async (t) => {
  for (const [name, c] of Object.entries(FORMS)) {
    await t.test(name, () => assert.deepEqual(F.classifyGroup(c.fields.map(field)), c.expect));
  }
});

test('single fields', () => {
  const role = (f) => F.classifyField(field(f));
  assert.deepEqual(role({ type: 'password' }), { role: 'password', strong: false });
  assert.deepEqual(role({ type: 'password', autocomplete: 'current-password' }), { role: 'password', strong: true });
  assert.deepEqual(role({ type: 'password', autocomplete: 'new-password' }), { role: 'new-password', strong: true });
  assert.equal(role({ type: 'password', autocomplete: 'one-time-code' }).role, 'otp');
  assert.deepEqual(role({ autocomplete: 'section-login username' }), { role: 'username', strong: true });
  assert.deepEqual(role({ name: 'userEmail' }), { role: 'username', strong: false });
  assert.deepEqual(role({ type: 'email' }), { role: 'username', strong: true });
  assert.equal(role({ name: 'zipcode' }).role, null);
  assert.equal(role({ name: 'login', type: 'number' }).role, null);
  assert.equal(role({ name: 'username', type: 'hidden' }).role, null);
  assert.equal(role({ name: 'username', type: 'checkbox' }).role, null);
  assert.equal(role({ name: 'verification_code' }).role, 'otp');
  assert.equal(role({ ariaLabel: 'Email or phone' }).role, 'username');
  assert.equal(role({ placeholder: 'Search' }).role, null);
});

test('error indicators: what appears after a submission, and what a fresh page shows', () => {
  const ind = (d, strict) => F.isErrorIndicator(Object.assign({ role: null, ariaLive: null, className: '', id: '', text: '', visible: true }, d), strict);
  assert.equal(ind({ role: 'alert', text: 'Wrong password' }), true);
  assert.equal(ind({ role: 'alert', text: 'Wrong password' }, true), true);
  assert.equal(ind({ role: 'alert', text: 'We use cookies' }), true);
  assert.equal(ind({ role: 'alert', text: 'We use cookies' }, true), false);
  assert.equal(ind({ ariaLive: 'assertive', text: 'Session saved' }, true), false);
  assert.equal(ind({ className: 'form-error message', text: 'Please try later' }, true), true);
  assert.equal(ind({ id: 'login_error', text: 'Oops' }, true), true);
  assert.equal(ind({ className: 'alert alert-info', text: 'Welcome back' }, true), false);
  assert.equal(ind({ className: 'mirror-frame terrors', text: 'Fine' }, true), false);
  assert.equal(ind({ className: 'error', text: 'Bad', visible: false }), false);
  assert.equal(ind({ className: 'error', text: '' }), false);
  assert.equal(ind({ className: 'error', text: 'x'.repeat(301) }), false);
  assert.equal(ind({ text: 'Incorrect username or password.' }, true), true);
});

test('failure words', () => {
  for (const t of ['Incorrect username or password.', 'Invalid credentials', 'The password you entered doesn\'t match',
                   'Wrong password. Try again or click Forgot password to reset it.', 'Too many attempts', 'Your account is locked',
                   'We could not sign you in']) {
    assert.equal(F.isFailureText(t), true, t);
  }
  for (const t of ['Sign in to continue', 'Forgot password?', 'Welcome back, demo', 'Remember me', '', 'x']) {
    assert.equal(F.isFailureText(t), false, t);
  }
});

test('a form signature names the structure, never the values', () => {
  const form = { method: 'POST', action: '/session', fields: [{ type: 'text', name: 'u', autocomplete: 'username' }, { type: 'password', name: 'p' }] };
  const sig = F.formSignature(form);
  assert.match(sig, /^f1:[0-9a-f]{8}$/);
  assert.equal(F.formSignature(JSON.parse(JSON.stringify(form))), sig);
  assert.equal(F.formSignature(Object.assign({}, form, { fields: form.fields.map((f) => Object.assign({ value: 'secret' }, f)) })), sig);
  assert.notEqual(F.formSignature(Object.assign({}, form, { action: '/other' })), sig);
  assert.notEqual(F.formSignature({ method: 'post', action: '/session', fields: [{ type: 'text', name: 'x' }] }), sig);
});
