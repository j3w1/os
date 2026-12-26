'use strict';
// Password Manager service worker. It is the extension's only way to the native host: it takes every
// frame origin from Chrome's sender information, offers a typed password to the controller after a
// submission, and runs the login watch behind every save offer (lib/offers.js). The password a page submits
// reaches it from that frame's content script, to be offered; nothing from the vault ever does: the owner fills
// logins and saves offers in the private viewer's Password Manager panel, through the controller. The extension
// has no page (OM Browser's policy blocks its chrome-extension:// pages), so no DevTools runs code beside this
// worker. chrome.storage.session holds ids, origins, usernames and deadlines only, and nothing is written to the
// console.

importScripts('lib/common.js', 'lib/offers.js', 'lib/native.js');

const C = globalThis.CEPMCommon;
const W = globalThis.CEPMOffers;
const N = globalThis.CEPMNative;
const HOST = 'com.example.ce_browser';
const REMEMBER_MS = 3 * 60 * 1000;
const PROMPT_DELAYS = [0, 500, 1500, 3000];

const client = N.createClient({
  connect: () => chrome.runtime.connectNative(HOST),
  lastError: () => chrome.runtime.lastError,
});

// What survives the worker sleeping, in memory-only session storage.
const mem = { watches: {}, usernames: {} };
const timers = new Map();
const probes = new Map();
let loaded = null;

function refusal(reply) {
  const code = reply && C.CODES.includes(reply.code) ? reply.code : 'unavailable';
  return { ok: false, code, message: C.messageFor({ code }) };
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function load() {
  if (!loaded) {
    loaded = chrome.storage.session.get(['watches', 'usernames']).then((v) => {
      mem.watches = v.watches || {};
      mem.usernames = v.usernames || {};
      resume();
    }, () => resume());
  }
  return loaded;
}

function persist() {
  const now = Date.now();
  for (const tab of Object.keys(mem.usernames)) if (!(mem.usernames[tab].until > now)) delete mem.usernames[tab];
  return chrome.storage.session.set({ watches: mem.watches, usernames: mem.usernames })
    .catch(() => undefined);
}

function badge() {
  const n = Object.values(mem.watches).filter((w) => w.phase === 'savable').length;
  chrome.action.setBadgeText({ text: n ? String(n) : '' }).catch(() => undefined);
  if (n) chrome.action.setBadgeBackgroundColor({ color: '#0a66d8' }).catch(() => undefined);
  // The toolbar icon has no popup (OM Browser's policy blocks the extension's pages): its title says what the badge counts.
  chrome.action.setTitle({ title: n ? 'OS Password Manager: ' + n + (n === 1 ? ' login waits' : ' logins wait')
    + ' in the OM Browser viewer\'s Password Manager panel' : 'OS Password Manager' }).catch(() => undefined);
}

function arm(w) {
  clearTimeout(timers.get(w.id));
  const at = w.phase === 'savable' ? w.expires_at : w.deadline;
  if (at === null || at === undefined) return;
  timers.set(w.id, setTimeout(() => apply(w.id, { type: 'timeout' }), Math.max(0, at - Date.now()) + 50));
}

// Navigation and tab events matter only while a login is being watched. Their listeners exist only then,
// so the worker is not woken for every navigation in the browser.
let listening = false;

function listen() {
  const want = Object.values(mem.watches).some(W.isActive);
  if (want === listening) return;
  listening = want;
  const op = want ? 'addListener' : 'removeListener';
  chrome.webNavigation.onCommitted[op](onCommitted);
  chrome.webNavigation.onHistoryStateUpdated[op](onHistory);
  chrome.tabs.onRemoved[op](onTabRemoved);
}

// A worker that woke up again picks up its watches: the due ones end, the others keep their timers.
function resume() {
  const now = Date.now();
  for (const w of Object.values(mem.watches)) {
    if (W.isActive(w)) client.hold();
    if (W.due(w, now)) apply(w.id, { type: 'timeout' });
    else arm(w);
  }
  listen();
  badge();
}

async function apply(id, ev) {
  const before = mem.watches[id];
  if (!before) {
    if (ev.type === 'created' && ev.offer_id) client.request('native.dismiss', { offer_id: ev.offer_id });
    return;
  }
  const { watch, actions } = W.step(before, ev, Date.now());
  if (W.isActive(before) && !W.isActive(watch)) client.release();
  if (watch.phase === 'closed') {
    delete mem.watches[id];
    clearTimeout(timers.get(id));
    timers.delete(id);
    probes.delete(id);
    if (before.phase === 'savable') {
      chrome.tabs.sendMessage(watch.tabId, { type: 'offer_closed', offer_id: watch.offer_id }, { frameId: 0 }).catch(() => undefined);
    }
  } else {
    mem.watches[id] = watch;
    if (watch.phase !== before.phase || watch.deadline !== before.deadline) arm(watch);
  }
  listen();
  await persist();
  badge();
  for (const action of actions) await run(watch, action);
}

async function run(w, action) {
  if (action.do === 'probe') {
    probe(w, action.frameId, action.delay);
  } else if (action.do === 'report') {
    const r = await client.request('native.login_result', { offer_id: w.offer_id, outcome: action.outcome, signal: action.signal });
    await apply(w.id, { type: 'reported', ok: r.ok === true });
  } else if (action.do === 'prompt') {
    await prompt(w);
  } else if (action.do === 'dismiss') {
    await client.request('native.dismiss', { offer_id: action.offer_id || w.offer_id });
  }
}

// Ask the document that replaced the login (or the same one, after a history change) what it shows,
// after `delay` ms (again and again while it shows a code or a person's step).
function probe(w, frameId, delay) {
  const token = {};
  probes.set(w.id, token);
  let i = 0;
  const attempt = async () => {
    const current = mem.watches[w.id];
    if (probes.get(w.id) !== token || !current || current.outcome) return;
    try {
      const r = await chrome.tabs.sendMessage(w.tabId, { type: 'probe' }, { frameId });
      if (probes.get(w.id) !== token) return;
      if (r && typeof r === 'object') {
        probes.delete(w.id);
        await apply(w.id, { type: 'page_state', login_form: r.login_form === true, error: r.error === true,
                            challenge: W.CHALLENGES.includes(r.challenge) ? r.challenge : null });
        return;
      }
    } catch (e) {
      // the new document has no content script yet
    }
    i += 1;
    if (i < W.PROBE_DELAYS.length) {
      setTimeout(attempt, W.PROBE_DELAYS[i] - W.PROBE_DELAYS[i - 1]);
    } else {
      probes.delete(w.id);
      await apply(w.id, { type: 'probe_failed' });
    }
  };
  setTimeout(attempt, Number.isInteger(delay) && delay > 0 ? delay : W.PROBE_DELAYS[0]);
}

// The login worked: the page's top frame says a save waits in the viewer's panel (and the toolbar icon's badge
// counts it). The extension has no page of its own: OM Browser's policy blocks every chrome-extension:// page of it.
async function prompt(w) {
  const offer = { offer_id: w.offer_id, frame_origin: w.frame_origin, username: w.username };
  for (const delay of PROMPT_DELAYS) {
    await sleep(delay);
    if (!mem.watches[w.id] || mem.watches[w.id].phase !== 'savable') return;
    try {
      const reply = await chrome.tabs.sendMessage(w.tabId, { type: 'save_prompt', offer }, { frameId: 0 });
      if (reply && reply.ok) return;
    } catch (e) {
      // the top document is still loading; the badge still counts the offer
    }
  }
}

function findOffer(offerId) {
  return Object.values(mem.watches).find((w) => w.offer_id === offerId && w.phase === 'savable') || null;
}

// ---------- messages from content scripts (one per frame) ----------

const CONTENT = {
  async username_step(msg, ctx) {
    if (typeof msg.username !== 'string' || !msg.username || msg.username.length > 1024) return refusal({ code: 'refused' });
    mem.usernames[ctx.tabId] = { username: msg.username, frame_origin: ctx.frame_origin, until: Date.now() + REMEMBER_MS };
    await persist();
    return { ok: true };
  },

  async submitted(msg, ctx) {
    if (typeof msg.password !== 'string' || !msg.password || typeof msg.username !== 'string' || msg.username.length > 1024) {
      return refusal({ code: 'refused' });
    }
    const now = Date.now();
    let username = msg.username.trim();
    const typed = mem.usernames[ctx.tabId];
    if (!username && typed && typed.until > now && typed.frame_origin === ctx.frame_origin) username = typed.username;
    const id = crypto.randomUUID();
    const watch = W.newWatch({ id, tabId: ctx.tabId, frameId: ctx.frameId, documentId: ctx.documentId,
                               frame_origin: ctx.frame_origin, username, now });
    mem.watches[id] = watch;
    client.hold();
    arm(watch);
    listen();
    // A navigation that committed before the listeners above existed: the frame holds another document now.
    if (ctx.documentId) {
      const frame = await chrome.webNavigation.getFrame({ tabId: ctx.tabId, frameId: ctx.frameId }).catch(() => null);
      if (!frame || frame.documentId !== ctx.documentId) await apply(id, { type: 'committed', frameId: frame ? ctx.frameId : 0 });
    }
    let password = msg.password;
    msg.password = null;
    const signature = /^[A-Za-z0-9:_-]{1,64}$/.test(msg.form_signature || '') ? msg.form_signature : 'f1:00000000';
    const r = await client.request('native.save_offer', { frame_origin: ctx.frame_origin, username, password, form_signature: signature });
    password = null;
    if (r.ok === true && typeof r.offer_id === 'string') await apply(id, { type: 'created', offer_id: r.offer_id, expires_in: r.expires_in });
    else await apply(id, { type: 'refused', code: r.code });
    return { ok: true };
  },

  async signal(msg, ctx) {
    if (!['error_visible', 'form_gone', 'challenge'].includes(msg.kind)) return refusal({ code: 'refused' });
    for (const w of Object.values(mem.watches)) {
      if (w.tabId === ctx.tabId && w.frameId === ctx.frameId && (!w.documentId || w.documentId === ctx.documentId) && W.isActive(w)) {
        await apply(w.id, { type: msg.kind });
      }
    }
    return { ok: true };
  },

  async dismiss(msg, ctx) {
    const w = findOffer(msg.offer_id);
    if (!w || w.tabId !== ctx.tabId || ctx.frameId !== 0) return refusal({ code: 'no_offer' });
    await apply(w.id, { type: 'dismissed' });
    return { ok: true };
  },
};

// Only content scripts of http(s) frames: the extension has no page (no popup), and nothing else may message it.
function context(sender) {
  const frameOrigin = C.canonicalOrigin(sender.origin);
  if (!sender.tab || typeof sender.tab.id !== 'number' || typeof sender.frameId !== 'number' || !frameOrigin) return null;
  return { tabId: sender.tab.id, frameId: sender.frameId, documentId: sender.documentId || null, frame_origin: frameOrigin };
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (sender.id !== chrome.runtime.id || !msg || typeof msg.type !== 'string') return false;
  const ctx = context(sender);
  if (!ctx) return false;
  if (!Object.prototype.hasOwnProperty.call(CONTENT, msg.type)) return false;
  load().then(() => CONTENT[msg.type](msg, ctx)).then(sendResponse, () => sendResponse(refusal({ code: 'refused' })));
  return true;
});

// ---------- navigation and tabs ----------

async function navigated(details, type) {
  await load();
  for (const w of Object.values(mem.watches)) {
    if (w.tabId !== details.tabId || !W.isActive(w)) continue;
    if (type === 'committed' && details.documentId && details.documentId === w.documentId) continue;
    if (details.frameId === w.frameId || details.frameId === 0) await apply(w.id, { type, frameId: details.frameId });
  }
}

function onCommitted(d) {
  navigated(d, 'committed');
}

function onHistory(d) {
  navigated(d, 'history');
}

async function onTabRemoved(tabId) {
  await load();
  delete mem.usernames[tabId];
  for (const w of Object.values(mem.watches)) {
    if (w.tabId === tabId && W.isActive(w)) await apply(w.id, { type: 'timeout' });
  }
  await persist();
}

load();
