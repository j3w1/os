#!/usr/bin/env node
'use strict';
// Opt-in, synthetic real-binary regression. Never uses a managed profile or CDP endpoint.
// OM_BROWSER_ENGINE_MODULES=/path/to/reviewed/node_modules node tests/browser_internal_page_live.cjs SCRATCH REPORT.json
// SCRATCH must be a disposable task directory; all run material is retained for diagnosis.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const { spawnSync, execFileSync } = require('node:child_process');

// Become a subreaper before starting the fixture. Even daemonized Chromium helpers then remain
// accounted for: after the fixture exits, reap every adopted child and require ECHILD, not kill(0)
// of only the main browser. Forced cleanup is retained as a failure, never a passing test.
const SUPERVISE = String.raw`
import ctypes, errno, json, os, signal, subprocess, sys, time
if ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) != 0:
    raise OSError(ctypes.get_errno(), 'subreaper setup failed')
p = subprocess.Popen(sys.argv[1:])
try:
    code = p.wait(timeout=90)
except subprocess.TimeoutExpired:
    p.terminate()
    try: code = p.wait(timeout=5)
    except subprocess.TimeoutExpired:
        p.kill(); code = p.wait()
    code = 1
reaped, forced = [], []
def reap():
    while True:
        try: pid, status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError: return True
        if not pid: return False
        reaped.append({'pid': pid, 'status': status})
complete = False
for sig, duration in [(None, 2), (signal.SIGTERM, 5), (signal.SIGKILL, 5)]:
    end = time.monotonic() + duration
    while time.monotonic() < end:
        if reap(): complete = True; break
        if sig is not None:
            children = open('/proc/self/task/%s/children' % os.getpid()).read().split()
            for child in children:
                try: os.kill(int(child), sig); forced.append({'pid': int(child), 'signal': int(sig)})
                except ProcessLookupError: pass
        time.sleep(.05)
    if complete: break
report = sys.argv[-1]
try:
    with open(report) as f: result = json.load(f)
except (OSError, ValueError): result = {'passed': False, 'failure': 'fixture produced no valid report'}
result['supervisor_cleanup'] = {'subreaper': True, 'no_children_ECHILD': complete, 'reaped': reaped, 'forced': forced}
result['passed'] = bool(result.get('passed') and code == 0 and complete and not forced)
with open(report, 'w') as f: json.dump(result, f, indent=2); f.write('\n')
print(json.dumps(result))
sys.exit(0 if result['passed'] else 1)
`;
// Observation only: the engine child preloads this same fixture file. Every original Session
// call/event is forwarded unchanged, and the trace is written only into the fresh task directory.
if (require.main !== module) {
  const { Session } = require('../kit/browser/engine/lib/cdp');
  const trace = value => fs.appendFileSync(process.env.OM_PROXY_TRACE, JSON.stringify(value) + '\n');
  const send = Session.prototype.send;
  Session.prototype.send = async function(method, params, timeout) {
    const observed = method.startsWith('Fetch.');
    const row = { session: this.sessionId, target: this.targetId, method, params };
    if (observed) trace({ phase: 'send', ...row });
    try {
      const result = await send.call(this, method, params, timeout);
      if (observed) trace({ phase: 'done', ...row });
      return result;
    } catch (error) { if (observed) trace({ phase: 'error', ...row, error: error.message }); throw error; }
  };
  return;
}

if (process.argv[2] !== '--fixture') {
  assert.equal(process.argv.length, 4, 'provide SCRATCH and REPORT.json');
  const report = process.argv[3];
  const result = spawnSync('python3', ['-I', '-c', SUPERVISE, process.execPath, __filename, '--fixture', process.argv[2], report],
    { stdio: 'inherit' });
  if (result.error) throw result.error;
  process.exit(result.status === 0 ? 0 : 1);
}

const { EngineProcess, initParams, until } = require('../kit/browser/engine/test/support/harness');
const { modulesDir, loadModules } = require('../kit/browser/engine/lib/modules');
const live = require('../kit/browser/engine/test/live/support');
const scratch = path.resolve(process.argv[3]), reportPath = path.resolve(process.argv[4]);
assert.ok(path.isAbsolute(process.argv[3]) && path.isAbsolute(process.argv[4]));
const dir = fs.mkdtempSync(path.join(scratch, 'l-')), traceFile = path.join(dir, 'cdp-trace.jsonl');
fs.writeFileSync(traceFile, '');
const record = { kind: 'isolated synthetic Chromium proxy and browser protection checks', dir,
  instance: 'main',
  source: execFileSync('git', ['rev-parse', 'HEAD'], { cwd: path.join(__dirname, '..'), encoding: 'utf8' }).trim(),
  tree: execFileSync('git', ['rev-parse', 'HEAD^{tree}'], { cwd: path.join(__dirname, '..'), encoding: 'utf8' }).trim(),
  checks: [], http_requests: [], connect_attempts: [], cleanup: {}, passed: false,
  limitations: [
    'CONNECT attempts are transport observations, not proof of HTTPS HTTP/body forwarding; no zero-DNS/zero-transport claim.'] };
let engine, launcher, xvfb, proxy;
const connections = new Set();
const trace = () => fs.readFileSync(traceFile, 'utf8').trim().split('\n').filter(Boolean).map(line => JSON.parse(line));
async function exited(proc, ms = 7000) {
  if (proc.exitCode !== null || proc.signalCode !== null) return { code: proc.exitCode, signal: proc.signalCode };
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('fixture process did not exit')), ms);
    proc.once('exit', (code, signal) => { clearTimeout(timer); resolve({ code, signal }); });
  });
}
async function check(name, fn) { const facts = await fn(); record.checks.push({ name, passed: true, facts }); }
(async () => {
  try {
    const mods = loadModules(); record.dependencies = { dir: mods.dir, versions: mods.versions };
    for (const name of ['profile', 'downloads', 'logs', 'home', 'tmp']) fs.mkdirSync(path.join(dir, name));
    // Relative TMPDIR avoids Chromium's long SingletonSocket suffix while retaining all bytes here.
    process.chdir(dir);
    proxy = http.createServer((req, res) => {
      let body = '';
      req.on('data', bytes => { body += bytes; });
      req.on('end', () => {
        record.http_requests.push({ method: req.method, url: req.url, body });
        res.writeHead(200, { 'content-type': 'text/html' }); res.end('<title>Forwarding control</title>');
      });
    });
    // Do not tunnel: a CONNECT observation alone cannot distinguish speculative transport.
    proxy.on('connect', (req, socket) => { record.connect_attempts.push(req.url); socket.end('HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n'); });
    proxy.on('connection', socket => { connections.add(socket); socket.on('close', () => connections.delete(socket)); });
    await new Promise(resolve => proxy.listen(0, '127.0.0.1', resolve));
    record.proxy_port = proxy.address().port;
    xvfb = await live.startXvfb(path.join(dir, 'logs/xvfb.log'));
    record.display = xvfb.display; record.display_pid = xvfb.proc.pid;
    live.seedProfile(path.join(dir, 'profile'), path.join(dir, 'downloads'));
    const socket = path.join(dir, 'c.sock'); assert.ok(Buffer.byteLength(socket) < 104);
    launcher = await live.startLauncher({ socket, profileDir: path.join(dir, 'profile'), display: xvfb.display,
      logFile: path.join(dir, 'logs/chromium.log'), modulesDir: modulesDir(),
      env: { HOME: path.join(dir, 'home'), TMPDIR: 'tmp' },
      extra: ['--disable-background-networking', '--disable-component-update',
        '--proxy-server=http://127.0.0.1:' + record.proxy_port, '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1'] });
    assert.equal(launcher.endpoint, 'ws+unix://' + socket + ':/devtools/browser');
    record.endpoint = launcher.endpoint; record.launcher_pid = launcher.proc.pid; record.chromium_pid = launcher.chromiumPid;
    engine = new EngineProcess({ env: { HOME: path.join(dir, 'home'), TMPDIR: path.join(dir, 'tmp'),
      NODE_OPTIONS: '--require=' + __filename, OM_PROXY_TRACE: traceFile } });
    record.engine_pid = engine.child.pid;
    await check('actual engine.init version with no RPC error', async () => {
      const reply = await engine.rpc('engine.init', initParams(dir, launcher.endpoint, { allowed_tools: [] }), 45000);
      record.init_reply = reply;
      assert.equal(reply.error, undefined); assert.match(reply.result.browser_version, /^\d+\./);
      assert.match(reply.result.product, /Chrome|Chromium/); return reply.result;
    });
    const cdp = async (target, method, params = {}) => (await engine.call('cdp.send', { target, method, params }, 15000)).result;
    const target = (await cdp('browser', 'Target.createTarget', { url: 'about:blank' })).targetId;
    await check('new tab starts without Fetch interception', async () => {
      assert.ok(!trace().some(r => r.method.startsWith('Fetch.')));
      return { intercepted: false };
    });
    const evaluate = async expression => {
      const r = await cdp(target, 'Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true });
      assert.equal(r.exceptionDetails, undefined, JSON.stringify(r.exceptionDetails)); return r.result.value;
    };
    await check('proxy control observes actual ordinary HTTP POST body forwarding', async () => {
      await cdp(target, 'Page.navigate', { url: 'http://forward-control.fixture.test/control' });
      await until(async () => await evaluate('document.title') === 'Forwarding control', 5000);
      assert.equal(await evaluate("fetch('/control-body', {method:'POST', body:'synthetic-canary-body'}).then(r=>r.status)"), 200);
      const forwarded = record.http_requests.find(q => q.method === 'POST' && q.url.endsWith('/control-body'));
      assert.equal(forwarded?.body, 'synthetic-canary-body'); return forwarded;
    });
    await check('ordinary proxy tunnel failure reaches the browser', async () => {
      const navigation = await cdp(target, 'Page.navigate', { url: 'https://passthrough.fixture.test/control' });
      await until(() => record.connect_attempts.includes('passthrough.fixture.test:443'), 5000);
      assert.equal(navigation.errorText, 'net::ERR_TUNNEL_CONNECTION_FAILED'); return navigation;
    });
    for (const url of ['https://blocked.fixture.test/ordinary-denied', 'https://blocked.fixture.test:444/wrong-port']) {
      await check('ordinary proxy navigation ' + url, async () => {
        const navigation = await cdp(target, 'Page.navigate', { url });
        assert.equal(navigation.errorText, 'net::ERR_TUNNEL_CONNECTION_FAILED');
        assert.ok(!trace().some(r => r.method.startsWith('Fetch.')));
        return navigation;
      });
    }
    await check('browser termination and global certificate override remain protected', async () => {
      for (const method of ['Browser.close', 'Security.setIgnoreCertificateErrors']) {
        const reply = await engine.rpc('cdp.send', { target: 'browser', method, params: { ignore: true } });
        assert.equal(reply.error?.data?.refusal, 'forbidden_method');
      }
      assert.match((await cdp('browser', 'Browser.getVersion')).product, /Chrome|Chromium/); return { refused: true, browser_alive: true };
    });
    await check('no Fetch continuation or blocked HTTP forwarding', async () => {
      assert.ok(!trace().some(r => r.method === 'Fetch.continueRequest'));
      assert.ok(!record.http_requests.some(q => q.url.includes('blocked.fixture.test')));
      return { continue_requests: 0, blocked_http_requests: 0 };
    });
    record.passed = true;
  } catch (error) {
    record.failure = { name: error.name, message: error.message, stack: error.stack, rpc: error.rpc || null };
  } finally {
    const clean = async (name, fn) => {
      try { record.cleanup[name] = await fn(); } catch (error) { record.cleanup[name] = { failure: error.message }; record.passed = false; }
    };
    if (engine) await clean('engine', async () => {
      await engine.call('engine.shutdown', undefined, 5000);
      const exit = await engine.waitExit(7000); assert.equal(exit.code, 0); assert.equal(live.alive(engine.child.pid), false);
      return { ...exit, alive: false };
    });
    if (launcher) await clean('launcher_and_chromium', async () => {
      launcher.proc.kill('SIGTERM'); const exit = await exited(launcher.proc);
      assert.equal(exit.code, 0); assert.equal(live.alive(launcher.proc.pid), false); assert.equal(live.alive(launcher.chromiumPid), false);
      assert.equal(fs.existsSync(path.join(dir, 'c.sock')), false); return { ...exit, chromium_alive: false, launcher_alive: false, socket_absent: true };
    });
    if (xvfb) await clean('display', async () => {
      xvfb.proc.kill('SIGTERM'); const exit = await exited(xvfb.proc);
      const n = xvfb.display.slice(1); assert.equal(live.alive(xvfb.proc.pid), false);
      await until(() => !fs.existsSync('/tmp/.X11-unix/X' + n) && !fs.existsSync('/tmp/.X' + n + '-lock'), 3000);
      return { ...exit, alive: false, socket_absent: true, lock_absent: true };
    });
    if (proxy) await clean('proxy', async () => {
      for (const socket of connections) socket.destroy();
      await new Promise((resolve, reject) => proxy.close(error => error ? reject(error) : resolve()));
      assert.equal(proxy.listening, false); await until(() => connections.size === 0, 3000);
      return { listening: false, connections: 0 };
    });
    record.trace = traceFile; record.engine_stderr = engine?.stderr || '';
    if (fs.existsSync(traceFile)) record.cdp_trace = trace();
    fs.writeFileSync(reportPath, JSON.stringify(record, null, 2) + '\n');
    process.exitCode = record.passed ? 0 : 1;
  }
})();
