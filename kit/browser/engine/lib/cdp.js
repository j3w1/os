'use strict';
// Raw CDP sessions on Playwright's own connection.
//
// The launcher's pipe is one connection, and Playwright owns it. Playwright's public CDPSession
// only reaches pages (context.newCDPSession) and the browser (browser.newBrowserCDPSession); flat
// sessions to other targets (service workers, tabs, out-of-process iframes) need the server-side
// CDPSession, which Playwright itself uses for newCDPSession: rootSession.attachToTarget(targetId)
// with flatten. The engine runs Playwright in-process, so it reaches that object through the
// in-process connection's toImpl(). assertInternals() checks the shape once at init so a
// Playwright update that changes it fails loudly instead of misrouting messages.
//
// Every session the engine creates is registered here and detached when it is no longer needed:
// on the shared pipe Chromium never cleans up after a client.

const { failed } = require('./rpc');

function serverBrowser(browser) {
  const toImpl = browser && browser._connection && browser._connection.toImpl;
  if (typeof toImpl !== 'function') throw failed('playwright_internals_changed', 'Playwright is not running in-process');
  return toImpl(browser);
}

function assertInternals(crBrowser) {
  const ok = crBrowser && crBrowser._connection && typeof crBrowser._connection.createBrowserSession === 'function'
    && crBrowser._session && typeof crBrowser._session.send === 'function';
  if (!ok) throw failed('playwright_internals_changed', 'Playwright server objects do not have the expected shape');
}

function cdpFailure(e, method) {
  const text = String((e && e.message) || e);
  if (/No target with given id|Target closed|Session closed|session closed|No session with given id|Most likely the page has been closed/i.test(text))
    return failed('target_gone', `${method}: target is gone`);
  if (/has been closed|Browser closed|Target page, context or browser has been closed|not connected/i.test(text))
    return failed('not_connected', `${method}: connection closed`);
  // Protocol errors name the method and Chromium's reason; never the parameters.
  const reason = text.replace(/^Protocol error \([^)]*\):\s*/, '').split('\n')[0].slice(0, 300);
  return failed('cdp_error', `${method}: ${reason}`, { cdp_message: reason });
}

class Session {
  constructor(registry, raw, targetId, label) {
    this.registry = registry;
    this.raw = raw;               // server-side CDPSession
    this.targetId = targetId;     // 'browser' for browser sessions
    this.label = label;
    this.closed = false;
    this.listeners = [];
    raw.on('event', ev => { for (const l of this.listeners) if (l.method === ev.method || l.method === '*') l.fn(ev.params, ev.method); });
    raw.once('close', () => this._closed());
  }

  get sessionId() { return this.raw._session && this.raw._session._sessionId; }

  on(method, fn) { this.listeners.push({ method, fn }); return this; }

  async send(method, params = {}, timeoutMs = 30_000, { onLateReply } = {}) {
    if (this.closed) throw failed('target_gone', `${method}: session is closed`);
    let timer;
    let timedOut = false;
    const rawPromise = this.raw._send(method, params);
    if (typeof onLateReply === 'function') {
      rawPromise.then(res => { if (timedOut) onLateReply(res); }, () => {});
    }
    const timeout = new Promise((_, reject) => {
      timer = setTimeout(() => {
        timedOut = true;
        reject(failed('timeout', `${method}: no reply within ${timeoutMs} ms`));
      }, timeoutMs);
    });
    try {
      return await Promise.race([rawPromise, timeout]);
    } catch (e) {
      if (e && e.data && e.data.reason) throw e;
      throw cdpFailure(e, method);
    } finally {
      clearTimeout(timer);
    }
  }

  async attachChild(targetId, label) {
    let child;
    try { child = await this.raw.attachToTarget(targetId); } catch (e) { throw cdpFailure(e, 'Target.attachToTarget'); }
    return this.registry._add(new Session(this.registry, child, targetId, label));
  }

  // A child that Chromium attached on its own (auto-attach): Target.attachedToTarget named it.
  adoptChild(sessionId, targetId, label) {
    const Ctor = this.raw.constructor;
    return this.registry._add(new Session(this.registry, new Ctor(this.raw._session, sessionId), targetId, label));
  }

  // Not Playwright's CRSession.detach(): that first sends Runtime.runIfWaitingForDebugger to the
  // target, which never answers while a JavaScript dialog blocks the renderer. Detaching is a
  // browser-side command on the parent session and always answers.
  async detach() {
    if (this.closed) return;
    const crs = this.raw._session;
    const parent = crs && crs._parentSession;
    if (parent && !parent._closed) {
      let timer;
      try {
        await Promise.race([parent.send('Target.detachFromTarget', { sessionId: crs._sessionId }),
          new Promise((_, reject) => { timer = setTimeout(() => reject(new Error('timeout')), 5000); })]);
      } catch { /* already detached, or the connection is gone */ } finally { clearTimeout(timer); }
    }
    try { crs.dispose(); } catch { /* already disposed */ }
    this._closed();
  }

  _closed() {
    if (this.closed) return;
    this.closed = true;
    this.registry.sessions.delete(this);
    if (this.onClose) this.onClose();
  }
}

class Sessions {
  constructor(crBrowser) {
    this.cr = crBrowser;
    this.sessions = new Set();
  }

  _add(s) { this.sessions.add(s); return s; }

  async browserSession(label) {
    let raw;
    try { raw = await this.cr._connection.createBrowserSession(); } catch (e) { throw cdpFailure(e, 'Target.attachToBrowserTarget'); }
    return this._add(new Session(this, raw, 'browser', label));
  }

  // Detach children before parents so every Target.detachFromTarget still has a live parent.
  async detachAll() {
    const all = [...this.sessions].reverse();
    for (const s of all) await s.detach();
  }

  count() { return this.sessions.size; }
}

module.exports = { Sessions, Session, serverBrowser, assertInternals, cdpFailure };
