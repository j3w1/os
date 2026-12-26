'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const W = require('../lib/offers.js');

const T0 = 1000000;
const watch = (o) => W.newWatch(Object.assign({ id: 'w1', tabId: 3, frameId: 0, documentId: 'D1', frame_origin: 'https://a.example', username: 'demo', now: T0 }, o));

// Run events through the machine; return the final watch and every action in order.
function run(w, events) {
  const actions = [];
  let now = T0;
  for (const ev of events) {
    now += 100;
    const out = W.step(w, ev, ev.at || now);
    w = out.watch;
    actions.push(...out.actions);
  }
  return { w, actions };
}

const created = { type: 'created', offer_id: 'o1', expires_in: 300 };

const clean = { type: 'page_state', login_form: false, error: false };

test('a navigation to a page without a login form is a success, reported before the prompt', () => {
  // Two looks, SETTLE_MS apart, both without a login form, an error or a code or a person's step.
  const { w, actions } = run(watch(), [created, { type: 'committed', frameId: 0 }, clean, clean, { type: 'reported', ok: true }]);
  assert.deepEqual(actions, [{ do: 'probe', frameId: 0 }, { do: 'probe', frameId: 0, delay: W.SETTLE_MS },
                             { do: 'report', outcome: 'success', signal: 'navigated' }, { do: 'prompt' }]);
  assert.equal(w.phase, 'savable');
  assert.equal(w.outcome, 'success');
});

test('the login form coming back is a failure: no prompt, ever', () => {
  const { w, actions } = run(watch(), [created, { type: 'committed', frameId: 0 }, { type: 'page_state', login_form: true, error: true },
                                       { type: 'reported', ok: true }, { type: 'page_state', login_form: false, error: false },
                                       { type: 'form_gone' }, { type: 'dismissed' }]);
  assert.deepEqual(actions, [{ do: 'probe', frameId: 0 }, { do: 'report', outcome: 'failure', signal: 'login_form_again' }]);
  assert.equal(w.phase, 'closed');
  assert.equal(w.closed, 'failure');
});

test('a visible error in the same document is a failure', () => {
  const { w, actions } = run(watch(), [created, { type: 'error_visible' }, { type: 'reported', ok: true }]);
  assert.deepEqual(actions, [{ do: 'report', outcome: 'failure', signal: 'error_visible' }]);
  assert.equal(w.closed, 'failure');
});

test('an error on the next page is a failure even without the form', () => {
  const { actions } = run(watch(), [created, { type: 'committed', frameId: 0 }, { type: 'page_state', login_form: false, error: true }]);
  assert.deepEqual(actions.slice(-1), [{ do: 'report', outcome: 'failure', signal: 'error_visible' }]);
});

test('the form going away without an error is a success; a history change probes the same document', () => {
  let r = run(watch(), [created, { type: 'form_gone' }, { type: 'reported', ok: true }]);
  assert.deepEqual(r.actions, [{ do: 'report', outcome: 'success', signal: 'form_gone' }, { do: 'prompt' }]);
  r = run(watch(), [created, { type: 'history', frameId: 0 }, clean, clean]);
  assert.deepEqual(r.actions.slice(-1), [{ do: 'report', outcome: 'success', signal: 'history_changed' }]);
});

test('the first decision wins', () => {
  const { w, actions } = run(watch(), [created, { type: 'error_visible' }, { type: 'form_gone' }, { type: 'committed', frameId: 0 },
                                       { type: 'page_state', login_form: false, error: false }]);
  assert.equal(w.outcome, 'failure');
  assert.equal(actions.filter((a) => a.do === 'report').length, 1);
  assert.equal(actions.filter((a) => a.do === 'probe').length, 0);
});

test('signals from the old document stop counting once it has navigated', () => {
  const { w } = run(watch(), [created, { type: 'committed', frameId: 0 }, { type: 'error_visible' }, { type: 'form_gone' }]);
  assert.equal(w.outcome, null);
  assert.equal(w.phase, 'probing');
});

test('a decision before the offer exists is reported once it does', () => {
  let r = run(watch(), [{ type: 'committed', frameId: 0 }, clean, clean]);
  assert.equal(r.w.phase, 'decided');
  assert.deepEqual(r.actions, [{ do: 'probe', frameId: 0 }, { do: 'probe', frameId: 0, delay: W.SETTLE_MS }]);
  r = run(r.w, [created, { type: 'reported', ok: true }]);
  assert.deepEqual(r.actions, [{ do: 'report', outcome: 'success', signal: 'navigated' }, { do: 'prompt' }]);
});

test('no signal in time is unknown and never prompts', () => {
  const { w, actions } = run(watch(), [created, { type: 'timeout' }, { type: 'reported', ok: true }]);
  assert.deepEqual(actions, [{ do: 'report', outcome: 'unknown', signal: 'timeout' }]);
  assert.equal(w.closed, 'unknown');
});

test('a navigation whose page cannot be asked is unknown', () => {
  const { actions } = run(watch(), [created, { type: 'committed', frameId: 0 }, { type: 'probe_failed' }]);
  assert.deepEqual(actions.slice(-1), [{ do: 'report', outcome: 'unknown', signal: 'no_page_state' }]);
});

test('a decision just before the deadline still gets time for its report', () => {
  const late = T0 + W.WATCH_MS - 50;
  let w = W.step(watch(), created, T0 + 10).watch;
  const out = W.step(w, { type: 'form_gone' }, late);
  assert.equal(out.watch.phase, 'reporting');
  assert.ok(out.watch.deadline >= late + W.REPORT_MS);
  assert.equal(W.due(out.watch, T0 + W.WATCH_MS + 1), false);
  w = W.step(out.watch, { type: 'reported', ok: true }, late + 100).watch;
  assert.equal(w.phase, 'savable');
});

test('a success the controller did not take is not prompted', () => {
  const { w, actions } = run(watch(), [created, { type: 'form_gone' }, { type: 'reported', ok: false }]);
  assert.equal(actions.some((a) => a.do === 'prompt'), false);
  assert.equal(w.closed, 'report_failed');
});

test('a refused offer (an agent in control) closes the watch without a report', () => {
  const { w, actions } = run(watch(), [{ type: 'refused', code: 'agent_in_control' }, { type: 'form_gone' }]);
  assert.deepEqual(actions, []);
  assert.equal(w.closed, 'refused:agent_in_control');
});

test('an offer created after its watch ended is dismissed at once', () => {
  let r = run(watch(), [{ type: 'timeout' }]);
  assert.equal(r.w.phase, 'closed');
  r = run(r.w, [created]);
  assert.deepEqual(r.actions, [{ do: 'dismiss', offer_id: 'o1' }]);
});

test('a savable offer ends by dismissing or expiring (the owner saves it in the viewer, never here)', () => {
  const ok = run(watch(), [created, { type: 'form_gone' }, { type: 'reported', ok: true }]).w;
  assert.equal(run(ok, [{ type: 'saved' }]).w.phase, 'savable', 'the extension has no save');
  const d = run(ok, [{ type: 'dismissed' }]);
  assert.equal(d.w.closed, 'dismissed');
  assert.deepEqual(d.actions, [{ do: 'dismiss', offer_id: 'o1' }]);
  assert.equal(run(ok, [{ type: 'timeout' }]).w.closed, 'expired');
});

test('deadlines: an active watch at its deadline, a savable offer at its expiry', () => {
  const w = watch();
  assert.equal(W.due(w, T0 + W.WATCH_MS - 1), false);
  assert.equal(W.due(w, T0 + W.WATCH_MS), true);
  const ok = run(w, [created, { type: 'form_gone' }, { type: 'reported', ok: true }]).w;
  assert.equal(W.isActive(ok), false);
  assert.equal(W.due(ok, ok.expires_at - 1), false);
  assert.equal(W.due(ok, ok.expires_at), true);
  assert.ok(ok.expires_at > T0 + 299000);
});

test('watches keep only nonsecret fields', () => {
  const ok = run(watch(), [created, { type: 'form_gone' }, { type: 'reported', ok: true }]).w;
  assert.deepEqual(Object.keys(ok).sort(), ['challenge', 'clean', 'closed', 'created', 'deadline', 'documentId', 'expires_at', 'frame', 'frameId',
                                            'frame_origin', 'id', 'navigated', 'offer_id', 'outcome', 'phase', 'signal', 'tabId',
                                            'username', 'via']);
});

// ---------- a code or a person's step is not a login yet (PM-5) ----------

test('a navigation to a one-time-code page is not a success: the watch goes on, longer, and asks the page again', () => {
  const nav = { type: 'committed', frameId: 0 };
  const { w, actions } = run(watch(), [created, nav, { type: 'page_state', login_form: false, error: false, challenge: 'code' }]);
  assert.equal(w.outcome, null);
  assert.equal(w.phase, 'probing');
  assert.equal(w.challenge, 'code');
  assert.deepEqual(actions, [{ do: 'probe', frameId: 0 }, { do: 'probe', frameId: 0, delay: W.CHALLENGE_POLL_MS }]);
  assert.ok(w.deadline > T0 + W.WATCH_MS, 'more time than a plain watch');
  assert.ok(w.deadline <= w.expires_at - W.REPORT_MS, 'within the offer, leaving room for the report');
  // The code is still asked at the next look; then the code page is left for the account's page: a success.
  const later = run(w, [{ type: 'page_state', login_form: false, error: false, challenge: 'code' },
                        { type: 'committed', frameId: 0 }, { type: 'page_state', login_form: false, error: false, challenge: null },
                        { type: 'page_state', login_form: false, error: false, challenge: null }, { type: 'reported', ok: true }]);
  assert.deepEqual(later.actions, [{ do: 'probe', frameId: 0, delay: W.CHALLENGE_POLL_MS }, { do: 'probe', frameId: 0 },
                                   { do: 'probe', frameId: 0, delay: W.SETTLE_MS },
                                   { do: 'report', outcome: 'success', signal: 'challenge_passed' }, { do: 'prompt' }]);
  assert.equal(later.w.phase, 'savable');
});

test('every person\'s step holds the outcome the same way, and its time running out is unknown', () => {
  for (const kind of ['captcha', 'passkey', 'device_approval']) {
    const { w, actions } = run(watch(), [created, { type: 'committed', frameId: 0 },
                                         { type: 'page_state', login_form: false, error: false, challenge: kind },
                                         { type: 'timeout' }]);
    assert.deepEqual(actions.slice(-1), [{ do: 'report', outcome: 'unknown', signal: 'timeout' }], kind);
    assert.equal(w.outcome, 'unknown', kind);
  }
});

test('a code page that turns back into the login form, or shows an error, is a failure', () => {
  let r = run(watch(), [created, { type: 'committed', frameId: 0 }, { type: 'page_state', login_form: false, error: false, challenge: 'code' },
                        { type: 'committed', frameId: 0 }, { type: 'page_state', login_form: true, error: false, challenge: null }]);
  assert.deepEqual(r.actions.slice(-1), [{ do: 'report', outcome: 'failure', signal: 'login_form_again' }]);
  r = run(watch(), [created, { type: 'committed', frameId: 0 }, { type: 'page_state', login_form: false, error: true, challenge: 'code' }]);
  assert.deepEqual(r.actions.slice(-1), [{ do: 'report', outcome: 'failure', signal: 'error_visible' }]);
});

test('a single-page app: a history change to a code step waits; the step going away is the success', () => {
  const { w, actions } = run(watch(), [created, { type: 'history', frameId: 0 },
                                       { type: 'page_state', login_form: false, error: false, challenge: 'code' },
                                       { type: 'history', frameId: 0 }, clean, clean]);
  assert.deepEqual(actions, [{ do: 'probe', frameId: 0 }, { do: 'probe', frameId: 0, delay: W.CHALLENGE_POLL_MS },
                             { do: 'probe', frameId: 0 }, { do: 'probe', frameId: 0, delay: W.SETTLE_MS },
                             { do: 'report', outcome: 'success', signal: 'challenge_passed' }]);
  assert.equal(w.via, 'history');
});

test('the same document: the form giving way to a code step is no success until the step is gone too', () => {
  // content.js reports `challenge` (and no form_gone) while a code or a person's step shows where the form was.
  let r = run(watch(), [created, { type: 'challenge', kind: 'code' }]);
  assert.equal(r.w.outcome, null);
  assert.equal(r.w.challenge, 'code');
  assert.ok(r.w.deadline > T0 + W.WATCH_MS);
  assert.deepEqual(r.actions, []);
  r = run(r.w, [{ type: 'form_gone' }]);
  assert.deepEqual(r.actions, [{ do: 'report', outcome: 'success', signal: 'challenge_passed' }]);
  // Its time running out instead: unknown, never saved.
  r = run(watch(), [created, { type: 'challenge', kind: 'passkey' }, { type: 'timeout' }]);
  assert.deepEqual(r.actions, [{ do: 'report', outcome: 'unknown', signal: 'timeout' }]);
  // An error on the code step: a failure.
  r = run(watch(), [created, { type: 'challenge', kind: 'code' }, { type: 'error_visible' }]);
  assert.deepEqual(r.actions, [{ do: 'report', outcome: 'failure', signal: 'error_visible' }]);
});

test('one empty look is no success: a code step that comes later (a spinner, a form fetched after load) still holds it', () => {
  // The first look after the navigation shows nothing to pass; the code form appears before the second.
  const { w, actions } = run(watch(), [created, { type: 'committed', frameId: 0 }, clean,
                                       { type: 'page_state', login_form: false, error: false, challenge: 'code' }, clean]);
  assert.equal(w.outcome, null, 'the look after the code step appeared starts the count again');
  assert.deepEqual(actions, [{ do: 'probe', frameId: 0 }, { do: 'probe', frameId: 0, delay: W.SETTLE_MS },
                             { do: 'probe', frameId: 0, delay: W.CHALLENGE_POLL_MS }, { do: 'probe', frameId: 0, delay: W.SETTLE_MS }]);
  assert.deepEqual(run(w, [clean]).actions, [{ do: 'report', outcome: 'success', signal: 'challenge_passed' }]);
  // A new document starts the count again too.
  const again = run(watch(), [created, { type: 'committed', frameId: 0 }, clean, { type: 'committed', frameId: 0 }, clean]);
  assert.equal(again.w.outcome, null);
});

test('a challenge never stretches the watch past its offer', () => {
  const short = run(watch(), [{ type: 'created', offer_id: 'o1', expires_in: 30 }, { type: 'challenge', kind: 'code' }]).w;
  assert.equal(short.deadline, Math.max(T0 + W.WATCH_MS, short.expires_at - W.REPORT_MS));
});
