'use strict';
// The login watch behind every save offer: a pure state machine the service worker drives.
//
// A submission with a typed password starts a watch ('creating') while native.save_offer runs. Signals
// then decide the login's outcome once: a visible error in the same document, the form disappearing,
// or a navigation followed by the new document's state. A one-time code or a step only a person can do
// (a CAPTCHA, a passkey, a device approval) is not an outcome: the login is not done, so the watch goes
// on, longer (CHALLENGE_MS), asking the page again until the step is gone, and ends `unknown` when its
// time runs out. A new document is a success only once STABLE_LOOKS looks, SETTLE_MS apart, show no
// login form, error or such step (one may still be on its way: a spinner, a form fetched after the
// page loaded). The outcome is reported with native.login_result before anything else; only a
// reported success becomes 'savable' and prompts (the owner saves it in the viewer's Password Manager panel;
// the watch then ends with the offer's time, or a dismissal). step() returns the new watch and the actions
// to run, in order: probe, report, prompt, dismiss.

(function (root) {
  const WATCH_MS = 20000;
  const REPORT_MS = 10000;
  const PROBE_DELAYS = [600, 1500, 3000, 6000];
  const DEFAULT_TTL = 300;
  const CHALLENGE_MS = 180000;
  const CHALLENGE_POLL_MS = 2000;
  const STABLE_LOOKS = 2;
  const SETTLE_MS = 2000;
  const CHALLENGES = ['code', 'captcha', 'passkey', 'device_approval'];
  const ACTIVE = ['creating', 'watching', 'probing', 'decided', 'reporting'];

  function newWatch(o) {
    return {
      id: o.id, tabId: o.tabId, frameId: o.frameId, documentId: o.documentId || null,
      frame_origin: o.frame_origin, username: o.username || '',
      offer_id: null, expires_at: null, phase: 'creating', outcome: null, signal: null, navigated: false, via: null,
      frame: null, challenge: null, clean: 0, created: o.now, deadline: o.now + (o.watchMs || WATCH_MS), closed: null,
    };
  }

  function isActive(w) {
    return ACTIVE.includes(w.phase);
  }

  function decide(w, outcome, signal) {
    if (w.outcome) return [];
    w.outcome = outcome;
    w.signal = signal;
    if (w.offer_id) {
      w.phase = 'reporting';
      return [{ do: 'report', outcome, signal }];
    }
    w.phase = 'decided';
    return [];
  }

  function close(w, why) {
    w.phase = 'closed';
    w.closed = why;
  }

  // A code or a person's step stands between the password and the account: more time (within the offer's,
  // leaving room for the report), never an outcome.
  function challenged(w, kind, now) {
    w.challenge = kind;
    const limit = (w.expires_at !== null ? w.expires_at : w.created + DEFAULT_TTL * 1000) - REPORT_MS;
    w.deadline = Math.max(w.deadline, Math.min(now + CHALLENGE_MS, limit));
  }

  function success(w) {
    if (w.challenge) return 'challenge_passed';
    return w.via === 'history' ? 'history_changed' : 'navigated';
  }

  function step(watch, ev, now) {
    const w = Object.assign({}, watch);
    let actions = [];
    if (w.phase === 'closed') {
      // An offer that arrives after its watch ended is dropped at once.
      if (ev.type === 'created' && ev.offer_id) actions.push({ do: 'dismiss', offer_id: ev.offer_id });
      return { watch: w, actions };
    }
    switch (ev.type) {
      case 'created':
        if (w.phase !== 'creating' && w.phase !== 'decided') break;
        w.offer_id = ev.offer_id;
        w.expires_at = now + 1000 * (Number.isInteger(ev.expires_in) && ev.expires_in > 0 ? ev.expires_in : DEFAULT_TTL);
        if (w.phase === 'decided') {
          w.phase = 'reporting';
          actions.push({ do: 'report', outcome: w.outcome, signal: w.signal });
        } else {
          w.phase = w.navigated ? 'probing' : 'watching';
        }
        break;
      case 'refused':
        if (w.phase === 'creating' || w.phase === 'decided') close(w, 'refused:' + (ev.code || 'refused'));
        break;
      case 'committed':
      case 'history':
        if (w.outcome) break;
        w.navigated = true;
        w.via = ev.type;
        w.frame = ev.frameId;
        w.clean = 0;
        if (w.phase === 'watching') w.phase = 'probing';
        actions.push({ do: 'probe', frameId: ev.frameId });
        break;
      case 'page_state':
        if (w.outcome || !w.navigated) break;
        if (ev.login_form) actions = decide(w, 'failure', 'login_form_again');
        else if (ev.error) actions = decide(w, 'failure', 'error_visible');
        else if (CHALLENGES.includes(ev.challenge)) {
          // Not signed in yet: look at the page again shortly, until the step is gone or the time runs out.
          challenged(w, ev.challenge, now);
          w.clean = 0;
          actions.push({ do: 'probe', frameId: w.frame, delay: CHALLENGE_POLL_MS });
        } else if (w.clean + 1 < STABLE_LOOKS) {
          // Nothing left to pass, at this look: look again before calling it a success.
          w.clean += 1;
          actions.push({ do: 'probe', frameId: w.frame, delay: SETTLE_MS });
        } else actions = decide(w, 'success', success(w));
        break;
      case 'challenge':
        // The same document shows a code or a person's step where the password form was.
        if (!w.outcome && !w.navigated) challenged(w, CHALLENGES.includes(ev.kind) ? ev.kind : 'code', now);
        break;
      case 'probe_failed':
        if (!w.outcome && w.navigated) actions = decide(w, 'unknown', 'no_page_state');
        break;
      case 'error_visible':
        if (!w.outcome && !w.navigated) actions = decide(w, 'failure', 'error_visible');
        break;
      case 'form_gone':
        if (!w.outcome && !w.navigated) actions = decide(w, 'success', w.challenge ? 'challenge_passed' : 'form_gone');
        break;
      case 'timeout':
        if (w.phase === 'savable') {
          close(w, 'expired');
          break;
        }
        if (!w.offer_id) {
          close(w, w.outcome ? 'no_offer' : 'timeout');
          break;
        }
        if (w.phase === 'reporting') {
          close(w, 'report_lost');
          break;
        }
        actions = decide(w, 'unknown', 'timeout');
        break;
      case 'reported':
        if (w.phase !== 'reporting') break;
        if (ev.ok && w.outcome === 'success') {
          w.phase = 'savable';
          actions.push({ do: 'prompt' });
        } else {
          close(w, ev.ok ? w.outcome : 'report_failed');
        }
        break;
      case 'dismissed':
        if (w.phase === 'savable') {
          close(w, 'dismissed');
          actions.push({ do: 'dismiss', offer_id: w.offer_id });
        }
        break;
      default:
        break;
    }
    // A report in flight gets its own time, so a decision just before the deadline is still delivered.
    if (w.phase === 'reporting' && watch.phase !== 'reporting') w.deadline = Math.max(w.deadline, now + REPORT_MS);
    return { watch: w, actions };
  }

  // Whether the clock alone ends this watch: an active one at its deadline, a savable one at its expiry.
  function due(w, now) {
    if (w.phase === 'savable') return w.expires_at !== null && now >= w.expires_at;
    return isActive(w) && now >= w.deadline;
  }

  const api = { WATCH_MS, REPORT_MS, PROBE_DELAYS, DEFAULT_TTL, CHALLENGE_MS, CHALLENGE_POLL_MS, CHALLENGES, STABLE_LOOKS,
                SETTLE_MS, newWatch, isActive, step, due };
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.CEPMOffers = api;
})(typeof globalThis !== 'undefined' ? globalThis : this);
