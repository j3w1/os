#!/usr/bin/env node
'use strict';
// Minimal test launcher, the live tests' stand-in for the CE launcher (another track builds the
// real one). It starts Chromium with --remote-debugging-pipe and exposes the pipe as ONE WebSocket
// client endpoint on a 0600 Unix socket: one client at a time, the browser outlives every client,
// and closing the pipe (SIGTERM/SIGINT here) ends Chromium.
//
//   node launcher.js --chromium PATH --user-data-dir DIR --socket SOCK --display :N
//                    [--log FILE] [--reset-on-disconnect] [-- extra chromium flags]
//
// --reset-on-disconnect demonstrates the session hygiene a pipe launcher needs when a client goes
// away without cleaning up (crash, SIGKILL): Chromium only sees the one pipe connection, so it keeps
// that client's sessions, auto-attach (with waitForDebuggerOnStart) and download overrides.
// Prints one JSON line {"ready":true,...} on stdout when the socket listens.

const fs = require('node:fs');
const http = require('node:http');
const { spawn } = require('node:child_process');
const { loadModules } = require('../../lib/modules');

function parseArgs(argv) {
  const out = { extra: [] };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === '--') { out.extra = argv.slice(i + 1); break; }
    if (a === '--reset-on-disconnect') { out.reset = true; continue; }
    const key = a.replace(/^--/, '').replace(/-([a-z])/g, (_, c) => c.toUpperCase());
    out[key] = argv[++i];
  }
  return out;
}

const args = parseArgs(process.argv.slice(2));
for (const k of ['chromium', 'userDataDir', 'socket', 'display']) {
  if (!args[k]) { process.stderr.write(`launcher: missing --${k}\n`); process.exit(2); }
}
const { utilsBundle } = loadModules(args.modules);
const WebSocketServer = utilsBundle.wsServer;
const log = msg => process.stderr.write(`[launcher ${new Date().toISOString().slice(11, 23)}] ${msg}\n`);

const logFd = fs.openSync(args.log || '/dev/null', 'a');
const chrome = spawn(args.chromium, [
  '--remote-debugging-pipe',
  `--user-data-dir=${args.userDataDir}`,
  '--no-first-run', '--no-default-browser-check', '--password-store=basic',
  // As CE's launcher (FINALB-2): a page the tab leaves is destroyed, never kept with its field values and restored.
  '--disable-back-forward-cache',
  ...args.extra, 'about:blank',
], { stdio: ['ignore', logFd, logFd, 'pipe', 'pipe'], env: { ...process.env, DISPLAY: args.display } });
const toChrome = chrome.stdio[3];
const fromChrome = chrome.stdio[4];

// Ids the launcher itself uses on the pipe; never forwarded to a client.
const RESERVED_ID_BASE = 2_000_000_000;
let reservedId = RESERVED_ID_BASE;
const sessions = new Set();        // flat sessions seen on the pipe, for --reset-on-disconnect
const pendingAttach = new Map();   // client request id -> method, to learn session ids from replies
let client = null;

function sendToChrome(obj) { toChrome.write(JSON.stringify(obj) + '\0'); }

function track(msg) {
  if (msg.method === 'Target.attachedToTarget') sessions.add(msg.params.sessionId);
  else if (msg.method === 'Target.detachedFromTarget') sessions.delete(msg.params.sessionId);
  else if (msg.id !== undefined && pendingAttach.has(msg.id)) {
    pendingAttach.delete(msg.id);
    if (msg.result && msg.result.sessionId) sessions.add(msg.result.sessionId);
  }
}

let buf = Buffer.alloc(0);
fromChrome.on('data', chunk => {
  buf = Buffer.concat([buf, chunk]);
  let i;
  while ((i = buf.indexOf(0)) >= 0) {
    const text = buf.subarray(0, i).toString('utf8');
    buf = buf.subarray(i + 1);
    let msg;
    try { msg = JSON.parse(text); } catch { continue; }
    if (typeof msg.id === 'number' && msg.id >= RESERVED_ID_BASE) continue;
    track(msg);
    if (client) client.send(text);
  }
});

function resetPipeState() {
  // Detach what the departed client left attached, then turn its browser-wide switches off.
  for (const sessionId of [...sessions].reverse())
    sendToChrome({ id: reservedId++, method: 'Target.detachFromTarget', params: { sessionId } });
  sessions.clear();
  sendToChrome({ id: reservedId++, method: 'Target.setAutoAttach', params: { autoAttach: false, waitForDebuggerOnStart: false, flatten: true } });
  sendToChrome({ id: reservedId++, method: 'Target.setDiscoverTargets', params: { discover: false } });
  sendToChrome({ id: reservedId++, method: 'Browser.setDownloadBehavior', params: { behavior: 'default' } });
}

const server = http.createServer((req, res) => { res.writeHead(404); res.end(); });
const wss = new WebSocketServer({ server, maxPayload: 256 * 1024 * 1024 });
wss.on('connection', ws => {
  if (client) { ws.close(1013, 'one client at a time'); return; }
  client = ws;
  log('client connected');
  ws.on('message', data => {
    const text = data.toString('utf8');
    try {
      const msg = JSON.parse(text);
      if (msg.method === 'Target.attachToTarget' || msg.method === 'Target.attachToBrowserTarget') pendingAttach.set(msg.id, msg.method);
    } catch { /* forwarded as is; Chromium answers malformed input itself */ }
    toChrome.write(text + '\0');
  });
  ws.on('close', () => {
    client = null;
    pendingAttach.clear();
    log(`client disconnected; browser keeps running${args.reset ? ' (resetting pipe state)' : ''}`);
    if (args.reset) resetPipeState();
  });
});

try { fs.unlinkSync(args.socket); } catch { /* not there */ }
server.listen(args.socket, () => {
  fs.chmodSync(args.socket, 0o600);
  process.stdout.write(JSON.stringify({ ready: true, socket: args.socket, chromium_pid: chrome.pid }) + '\n');
});

let stopping = false;
function stop(signal) {
  if (stopping) return;
  stopping = true;
  log(`${signal}: closing the pipe`);
  toChrome.end();
  setTimeout(() => { try { chrome.kill('SIGKILL'); } catch { /* gone */ } }, 5000).unref();
}
process.on('SIGTERM', () => stop('SIGTERM'));
process.on('SIGINT', () => stop('SIGINT'));
chrome.on('exit', (code, signal) => {
  log(`chromium exited code=${code} signal=${signal}`);
  try { fs.unlinkSync(args.socket); } catch { /* already gone */ }
  process.exit(stopping ? 0 : 1);
});
