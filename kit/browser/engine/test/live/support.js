'use strict';
// Live-test plumbing: a free X display, the test launcher, a raw CDP client for checks made after
// the engine is gone, and XTEST input standing in for a person at the screen.

const fs = require('node:fs');
const path = require('node:path');
const { spawn, spawnSync } = require('node:child_process');

const CHROMIUM = process.env.CE_LIVE_CHROMIUM || '/usr/lib/chromium/chromium';
const sleep = ms => new Promise(r => setTimeout(r, ms));

// The Orca sandbox presets DISPLAY=:99 for its own Xvfb; never use it, nor any taken display.
function freeDisplay() {
  for (let n = 90; n < 200; n++) {
    if (n === 99) continue;
    if (fs.existsSync(`/tmp/.X11-unix/X${n}`) || fs.existsSync(`/tmp/.X${n}-lock`)) continue;
    return n;
  }
  throw new Error('no free X display between :90 and :199');
}

async function startXvfb(logFile) {
  const n = freeDisplay();
  const out = fs.openSync(logFile, 'a');
  const proc = spawn('Xvfb', [`:${n}`, '-screen', '0', '1280x800x24', '-nolisten', 'tcp'], { stdio: ['ignore', out, out] });
  for (let i = 0; i < 100 && !fs.existsSync(`/tmp/.X11-unix/X${n}`); i++) await sleep(50);
  if (!fs.existsSync(`/tmp/.X11-unix/X${n}`)) { proc.kill('SIGKILL'); throw new Error(`Xvfb :${n} did not start`); }
  return { display: `:${n}`, proc };
}

function seedProfile(profileDir, downloadsDir) {
  // What the host track seeds before a profile's first run: downloads stay in the profile's own
  // folder without a prompt, and developer mode is on (needed for reloads of unpacked extensions).
  fs.mkdirSync(path.join(profileDir, 'Default'), { recursive: true });
  fs.writeFileSync(path.join(profileDir, 'Default', 'Preferences'), JSON.stringify({
    download: { default_directory: downloadsDir, prompt_for_download: false, directory_upgrade: true },
    savefile: { default_directory: downloadsDir },
    extensions: { ui: { developer_mode: true } },
  }));
}

async function startLauncher({ socket, profileDir, display, logFile, modulesDir, extra = [], env = {} }) {
  const launcher = path.join(__dirname, 'launcher.js');
  const err = fs.openSync(logFile, 'a');
  const proc = spawn(process.execPath, [launcher, '--chromium', CHROMIUM, '--user-data-dir', profileDir, '--socket', socket,
    '--display', display, '--log', logFile, ...(modulesDir ? ['--modules', modulesDir] : []), '--', '--profile-directory=Default', ...extra],
  { stdio: ['ignore', 'pipe', err], env: { ...process.env, ...env } });
  const ready = await new Promise((resolve, reject) => {
    let buf = '';
    const t = setTimeout(() => reject(new Error('launcher not ready')), 30_000);
    proc.stdout.on('data', d => { buf += d; const i = buf.indexOf('\n'); if (i >= 0) { clearTimeout(t); resolve(JSON.parse(buf.slice(0, i))); } });
    proc.on('exit', c => { clearTimeout(t); reject(new Error(`launcher exited ${c}`)); });
  });
  return { proc, chromiumPid: ready.chromium_pid, endpoint: `ws+unix://${socket}:/devtools/browser` };
}

// One short raw CDP connection (the launcher serves one client at a time).
async function rawCdp(utilsBundle, endpoint, fn) {
  const ws = new utilsBundle.ws(endpoint);
  await new Promise((resolve, reject) => { ws.once('open', resolve); ws.once('error', reject); });
  let id = 0;
  const pending = new Map();
  ws.on('message', d => {
    const m = JSON.parse(d.toString());
    if (m.id && pending.has(m.id)) { const p = pending.get(m.id); pending.delete(m.id); m.error ? p.reject(new Error(m.error.message)) : p.resolve(m.result); }
  });
  const send = (method, params = {}, sessionId) => new Promise((resolve, reject) => {
    const i = ++id;
    pending.set(i, { resolve, reject });
    ws.send(JSON.stringify({ id: i, method, params, ...(sessionId ? { sessionId } : {}) }));
  });
  try { return await fn(send); } finally { await new Promise(r => { ws.once('close', r); ws.close(); }); }
}

const XTEST_PY = `
import ctypes, sys, time
x = ctypes.cdll.LoadLibrary('libX11.so.6'); t = ctypes.cdll.LoadLibrary('libXtst.so.6')
x.XOpenDisplay.restype = ctypes.c_void_p
x.XStringToKeysym.restype = ctypes.c_ulong; x.XStringToKeysym.argtypes = [ctypes.c_char_p]
x.XKeysymToKeycode.restype = ctypes.c_ubyte; x.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
t.XTestFakeMotionEvent.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_ulong]
t.XTestFakeKeyEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
x.XFlush.argtypes = [ctypes.c_void_p]
d = x.XOpenDisplay(None)
if not d: sys.exit('no display')
t.XTestFakeMotionEvent(d, -1, int(sys.argv[1]), int(sys.argv[2]), 0); x.XFlush(d); time.sleep(0.2)
kc = x.XKeysymToKeycode(d, x.XStringToKeysym(sys.argv[3].encode()))
t.XTestFakeKeyEvent(d, kc, 1, 0); x.XFlush(d); time.sleep(0.05); t.XTestFakeKeyEvent(d, kc, 0, 0); x.XFlush(d)
`;

// A person pressing a key with the pointer over the browser window (no window manager: keyboard
// focus follows the pointer).
function humanKey(display, key, x = 640, y = 300) {
  const r = spawnSync('python3', ['-I', '-c', XTEST_PY, String(x), String(y), key], { env: { ...process.env, DISPLAY: display }, encoding: 'utf8' });
  return r.status === 0;
}

function xtestAvailable() {
  const r = spawnSync('python3', ['-I', '-c', "import ctypes; ctypes.cdll.LoadLibrary('libXtst.so.6'); ctypes.cdll.LoadLibrary('libX11.so.6')"], { encoding: 'utf8' });
  return r.status === 0;
}

function alive(pid) {
  try { process.kill(pid, 0); return true; } catch { return false; }
}

module.exports = { startXvfb, seedProfile, startLauncher, rawCdp, humanKey, xtestAvailable, alive, sleep, CHROMIUM };
