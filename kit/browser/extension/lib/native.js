'use strict';
// The service worker's native port: opened when a request needs it, kept while requests or login watches
// are pending (an open native port keeps a Manifest V3 worker awake), closed after idleMs without
// either, which ends the host. Replies are matched by id. A port that drops answers every pending
// request with `unavailable`. A typed password passes through to the host once and is never kept or logged here;
// no reply carries a value.

(function (root) {
  function createClient(opts) {
    const connect = opts.connect;
    const idleMs = opts.idleMs || 15000;
    const timeoutMs = opts.timeoutMs || 130000;
    // Browsers refuse setTimeout called on another object ("Illegal invocation"), so wrap rather than copy.
    const timers = opts.timers || { setTimeout: (fn, ms) => setTimeout(fn, ms), clearTimeout: (id) => clearTimeout(id) };
    let port = null;
    let nextId = 1;
    let holds = 0;
    let idle = null;
    const pending = new Map();

    function unavailable(extra) {
      return Object.assign({ ok: false, code: 'unavailable', message: 'The OS Password Manager is not available right now.' }, extra || {});
    }

    function settle(id, reply) {
      const entry = pending.get(id);
      if (!entry) return;
      pending.delete(id);
      timers.clearTimeout(entry.timer);
      entry.resolve(reply);
      schedule();
    }

    function schedule() {
      if (idle !== null) {
        timers.clearTimeout(idle);
        idle = null;
      }
      if (port && pending.size === 0 && holds === 0) idle = timers.setTimeout(() => close(), idleMs);
    }

    function drop() {
      const entries = [...pending.keys()];
      for (const id of entries) settle(id, unavailable());
    }

    function open() {
      if (port) return port;
      let p;
      try {
        p = connect();
      } catch (e) {
        return null;
      }
      port = p;
      p.onMessage.addListener((msg) => {
        if (msg && Number.isInteger(msg.id) && pending.has(msg.id)) {
          const id = msg.id;
          const reply = Object.assign({}, msg);
          delete reply.id;
          settle(id, reply);
        }
      });
      p.onDisconnect.addListener(() => {
        if (opts.lastError) opts.lastError();   // read it, so Chrome does not report it as unchecked
        if (port === p) port = null;
        drop();
        schedule();
      });
      return p;
    }

    function request(op, fields) {
      return new Promise((resolve) => {
        const p = open();
        if (!p) {
          resolve(unavailable());
          return;
        }
        const id = nextId++;
        const timer = timers.setTimeout(() => settle(id, unavailable()), timeoutMs);
        pending.set(id, { resolve, timer, op });
        if (idle !== null) {
          timers.clearTimeout(idle);
          idle = null;
        }
        try {
          p.postMessage(Object.assign({}, fields || {}, { id, op }));
        } catch (e) {
          settle(id, unavailable());
        }
      });
    }

    function close() {
      if (idle !== null) {
        timers.clearTimeout(idle);
        idle = null;
      }
      const p = port;
      port = null;
      if (p) {
        try {
          p.disconnect();
        } catch (e) {
          // already gone
        }
      }
      drop();
    }

    // Keep the port (and so the worker) while a login watch is pending; release() when it ends.
    function hold() {
      holds++;
      open();
      schedule();
    }

    function release() {
      holds = Math.max(0, holds - 1);
      schedule();
    }

    return { request, close, hold, release, get open() { return port !== null; }, get pending() { return pending.size; } };
  }

  const api = { createClient };
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.CEPMNative = api;
})(typeof globalThis !== 'undefined' ? globalThis : this);
