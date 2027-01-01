'use strict';
// Test harness: spawns engine.js as the controller would, speaks its JSON-RPC, keeps every byte it
// wrote to stdout and stderr (for the no-secret checks), and sets up a fake browser.

const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawn } = require('node:child_process');
const { loadModules, modulesDir } = require('../../lib/modules');
const { FakeBrowser } = require('./fake-cdp');

const ENGINE_DIR = path.resolve(__dirname, '..', '..');
const ENGINE = path.join(ENGINE_DIR, 'engine.js');

// FakeBrowser.start listens without an error handler, so a socket it cannot create (a path longer than
// sun_path's 107 bytes under a long temporary folder: listen EINVAL) left every test waiting until its
// timeout: the WebSocket server re-emits the HTTP server's error, and with no listener that throws
// outside the test. Every test gets the fake through this module, so here start rejects with the reason.
const listenOnce = FakeBrowser.prototype.start;
FakeBrowser.prototype.start = function start(socketPath) {
  const started = listenOnce.call(this, socketPath);
  const { server, wss } = this;
  return new Promise((resolve, reject) => {
    const failed = e => reject(Object.assign(new Error(`the fake browser cannot listen on ${socketPath} ` +
      `(${socketPath.length} bytes): ${e.message}`), { code: e.code }));
    wss.once('error', failed);
    started.then(endpoint => { wss.removeListener('error', failed); resolve(endpoint); }, reject);
  });
};

function modules() {
  try {
    return loadModules();
  } catch (e) {
    throw new Error(`The engine's dependencies are missing or not the versions package.json names ` +
      `(${e.message}). Install them with ` +
      `\`npm ci --ignore-scripts --omit=dev\` in a folder outside the repository and set OM_BROWSER_ENGINE_MODULES to it.`);
  }
}

function tmpdir(prefix) {
  const base = process.env.OM_ENGINE_TEST_TMP || os.tmpdir();
  return fs.mkdtempSync(path.join(base, `om-engine-${prefix}-`));
}

const TICK_MS = 50;

// Whether any thread of the process runs, waits for a processor or waits for a disk.
function working(pid) {
  try {
    return fs.readdirSync(`/proc/${pid}/task`).some(tid => {
      const stat = fs.readFileSync(`/proc/${pid}/task/${tid}/stat`, 'latin1');
      return 'RD'.includes(stat[stat.lastIndexOf(')') + 2]);
    });
  } catch { return false; }                                 // it exited, or a thread did: that tick counts
}

class EngineProcess {
  constructor({ env = {}, args = [], redactionClock = false } = {}) {
    this.clockEnabled = redactionClock;
    this.clockPending = new Map();
    this.clockSequence = 0;
    const entry = redactionClock ? path.join(__dirname, 'redaction-clock.js') : ENGINE;
    this.child = spawn(process.execPath, [entry, '--modules', modulesDir(), ...args], {
      stdio: redactionClock ? ['pipe', 'pipe', 'pipe', 'ipc'] : ['pipe', 'pipe', 'pipe'], env: { ...process.env, ...env },
    });
    if (redactionClock) this.child.on('message', reply => {
      if (!reply || reply.kind !== 'redaction.advanced') return;
      const pending = this.clockPending.get(reply.id);
      if (pending) { this.clockPending.delete(reply.id); pending(reply); }
    });
    this.stdout = '';
    this.stderr = '';
    this.messages = [];
    this.pending = new Map();
    this.waiters = [];
    this.nextId = 1;
    let buf = '';
    this.child.stdout.on('data', d => {
      this.stdout += d;
      buf += d;
      let i;
      while ((i = buf.indexOf('\n')) >= 0) {
        const line = buf.slice(0, i);
        buf = buf.slice(i + 1);
        let msg;
        try { msg = JSON.parse(line); } catch { this.badLines = (this.badLines || 0) + 1; continue; }
        this.messages.push(msg);
        if (msg.id !== undefined && this.pending.has(msg.id)) { this.pending.get(msg.id)(msg); this.pending.delete(msg.id); }
        for (const w of [...this.waiters]) if (w.match(msg)) { this.waiters.splice(this.waiters.indexOf(w), 1); w.resolve(msg); }
      }
    });
    this.child.stderr.on('data', d => { this.stderr += d; });
    this.exited = new Promise(resolve => this.child.on('exit', (code, signal) => resolve({ code, signal })));
  }

  advanceRedaction(ms) {
    if (!this.clockEnabled) throw new Error('redaction clock was not selected');
    const id = ++this.clockSequence;
    return new Promise((resolve, reject) => {
      const timeout = setTimeout(() => { this.clockPending.delete(id); reject(new Error('clock ack missing')); }, 10000);
      this.clockPending.set(id, reply => {
        clearTimeout(timeout);
        if (reply.error) reject(new Error(reply.error));
        else resolve(reply.facts);
      });
      this.child.send({ kind: 'redaction.advance', id, ms });
    });
  }

  send(line) { this.child.stdin.write(line + '\n'); }

  rpc(method, params, timeoutMs = 30_000) {
    const id = this.nextId++;
    return new Promise((resolve, reject) => {
      // Only time in which the engine waits counts: on a busy host it may stand in the queue for a processor (#1319).
      let waited = 0;
      const t = setInterval(() => {
        if (!working(this.child.pid)) waited += TICK_MS;
        if (waited < timeoutMs) return;
        clearInterval(t);
        this.pending.delete(id);
        reject(new Error(`${method}: no reply in ${timeoutMs} ms`));
      }, TICK_MS);
      this.pending.set(id, msg => { clearInterval(t); resolve(msg); });
      this.send(JSON.stringify({ jsonrpc: '2.0', id, method, ...(params === undefined ? {} : { params }) }));
    });
  }

  async call(method, params, timeoutMs) {
    const msg = await this.rpc(method, params, timeoutMs);
    if (msg.error) throw Object.assign(new Error(`${method}: ${msg.error.message}`), { rpc: msg.error });
    return msg.result;
  }

  // Resolves with the first message (event or response) that matches, including earlier ones.
  waitFor(match, timeoutMs = 10_000) {
    const seen = this.messages.find(match);
    if (seen) return Promise.resolve(seen);
    return new Promise((resolve, reject) => {
      const w = { match, resolve };
      this.waiters.push(w);
      setTimeout(() => { const i = this.waiters.indexOf(w); if (i >= 0) { this.waiters.splice(i, 1); reject(new Error('event did not arrive')); } }, timeoutMs).unref();
    });
  }

  waitEvent(method, pred = () => true, timeoutMs) {
    return this.waitFor(m => m.method === method && pred(m.params), timeoutMs);
  }

  // Only messages that arrive after mark() was taken.
  mark() { return this.messages.length; }

  waitEventAfter(mark, method, pred = () => true, timeoutMs) {
    return this.waitFor(m => this.messages.indexOf(m) >= mark && m.method === method && pred(m.params), timeoutMs);
  }

  events(method) { return this.messages.filter(m => m.method === method).map(m => m.params); }

  async waitExit(timeoutMs = 15_000) {
    let t;
    const timeout = new Promise((_, reject) => { t = setTimeout(() => reject(new Error('engine did not exit')), timeoutMs); });
    try { return await Promise.race([this.exited, timeout]); } finally { clearTimeout(t); }
  }

  output() { return this.stdout + this.stderr; }

  kill() { try { this.child.kill('SIGKILL'); } catch { /* gone */ } }
}

async function until(fn, timeoutMs = 5000, what = 'condition') {
  const end = Date.now() + timeoutMs;
  while (Date.now() < end) {
    if (await fn()) return;
    await new Promise(r => setTimeout(r, 25));
  }
  throw new Error(`${what} did not hold within ${timeoutMs} ms`);
}

function initParams(dir, endpoint, extra = {}) {
  return {
    endpoint,
    downloads_dir: path.join(dir, 'downloads'),
    output_dir: path.join(dir, 'out'),
    cache_dir: path.join(dir, 'cache'),
    allowed_tools: ['browser_navigate', 'browser_snapshot', 'browser_click', 'browser_tabs', 'browser_handle_dialog'],
    connect_timeout_ms: 10_000,
    ...extra,
  };
}

// A fake browser with one ordinary page, plus an initialized engine attached to it.
async function startWorld({ pages = [{ targetId: 'PAGE0000000000000000000000000001', url: 'http://127.0.0.1:9/', title: 'home' }], env, args, init = true, initExtra, before, redactionClock = false } = {}) {
  const mods = modules();
  const dir = tmpdir('unit');
  fs.mkdirSync(path.join(dir, 'downloads'));
  const fake = new FakeBrowser({ utilsBundle: mods.utilsBundle });
  for (const p of pages) fake.addTarget(p);
  const endpoint = await fake.start(path.join(dir, 'cdp.sock'));
  if (before) await before({ fake, dir, endpoint });
  const engine = new EngineProcess({ env, args, redactionClock });
  let initResult = null;
  if (init) initResult = await engine.call('engine.init', initParams(dir, endpoint, initExtra));
  const close = async () => {
    if (engine.child.exitCode === null && engine.child.signalCode === null) {
      await engine.rpc('engine.shutdown', undefined, 15_000).catch(() => {});
      await engine.waitExit().catch(() => engine.kill());
    }
    await fake.stop();
    fs.rmSync(dir, { recursive: true, force: true });
  };
  return { fake, engine, dir, endpoint, initResult, close };
}

module.exports = { EngineProcess, startWorld, initParams, tmpdir, modules, until, ENGINE_DIR };
