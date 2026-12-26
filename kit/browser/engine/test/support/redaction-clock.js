'use strict';
// TEST ONLY. Compile the unchanged redactor and Engine with local timer bindings.
// All transport, CDP, RPC, shutdown, watcher and process timers keep native time.
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const Module = require('node:module');
const ROOT = path.resolve(__dirname, '..', '..');

function install(root = ROOT) {
  let now = 0, sequence = 0, inHolder = 0;
  const pending = new Map(), issued = new WeakSet();
  const timers = {
    setTimeout(fn, delay, ...args) {
      if (typeof fn !== 'function') throw new TypeError('callback must be a function');
      delay *= 1; // Native coercion also refuses Symbol/BigInt.
      delay = !Number.isFinite(delay) || delay < 1 || delay > 2 ** 31 - 1 ? 1 : Math.trunc(delay);
      const token = { unref() { token.unrefed = true; return token; }, unrefed: false };
      pending.set(token, { at: now + delay, delay, order: ++sequence, fn, args });
      issued.add(token);
      return token;
    },
    clearTimeout(token) { pending.delete(token); },
  };
  function compile(relative, scoped) {
    const filename = path.join(root, relative);
    const mod = new Module(filename, module);
    mod.filename = filename;
    mod.paths = Module._nodeModulePaths(path.dirname(filename));
    require.cache[filename] = mod;
    const body = fs.readFileSync(filename, 'utf8');
    vm.compileFunction(body, ['exports', 'require', 'module', '__filename', '__dirname', 'setTimeout', 'clearTimeout'],
      { filename })(mod.exports, mod.require.bind(mod), mod, filename, path.dirname(filename),
                     scoped.setTimeout, scoped.clearTimeout);
    mod.loaded = true;
    return mod.exports;
  }
  const redact = compile('lib/redact.js', timers);
  const exports = compile('lib/engine.js', {
    setTimeout(...args) { return inHolder ? timers.setTimeout(...args) : setTimeout(...args); },
    clearTimeout(token) { if (token && issued.has(token)) timers.clearTimeout(token); else clearTimeout(token); },
  });
  // Invoke the original production body exactly once. Capture all its delays,
  // including a WRONG short delay: selecting only HOLD_MS would hide that mutant.
  const original = exports.Engine.prototype._holdFilled;
  exports.Engine.prototype._holdFilled = function (...args) {
    inHolder++;
    try { return original.apply(this, args); } finally { inHolder--; }
  };
  return {
    redact, Engine: exports.Engine, timers,
    advance(ms) {
      if (!Number.isFinite(ms) || ms < 0) throw new Error('invalid clock delta');
      const end = now + ms;
      for (;;) {
        const next = [...pending].filter(([, t]) => t.at <= end)
          .sort((a, b) => a[1].at - b[1].at || a[1].order - b[1].order)[0];
        if (!next) break;
        const [token, t] = next;
        now = t.at;
        pending.delete(token);
        t.fn(...t.args);
      }
      now = end;
      return { now, held: redact.count(), delays: [...pending.values()].map(t => t.delay), unrefed: [...pending.keys()].map(t => t.unrefed) };
    },
  };
}
module.exports = { install };
if (require.main === module) {
  if (typeof process.send !== 'function') throw new Error('test IPC required');
  const clock = install();
  process.on('message', message => {
    if (!message || message.kind !== 'redaction.advance' || !Number.isSafeInteger(message.id)) return;
    try { process.send({ kind: 'redaction.advanced', id: message.id, facts: clock.advance(message.ms) }); }
    catch { process.send({ kind: 'redaction.advanced', id: message.id, error: 'clock advance failed' }); }
  });
  require(path.join(ROOT, 'engine.js'));
}
