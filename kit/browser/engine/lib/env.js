'use strict';
// Process environment the engine runs Playwright in.
//
// Debug switches are removed at start: with DEBUG=pw:protocol Playwright logs every CDP message,
// which would include the text page.fill_secret inserts. Caches, temporary files and artifacts go
// into the folders the controller names in engine.init, so nothing lands in /tmp, ~/.cache or
// ~/.cache/ms-playwright. Playwright reads some of these when it is loaded, which is why
// the engine loads it only after applyDirs().

const fs = require('node:fs');
const path = require('node:path');

const DROP = ['DEBUG', 'DEBUG_FILE', 'DEBUG_COLORS', 'DEBUG_DEPTH', 'DEBUG_HIDE_DATE', 'PWDEBUG',
  'PW_TEST_SOURCE_TRANSFORM', 'PLAYWRIGHT_FORCE_TTY', 'PW_CHROMIUM_ATTACH_TO_OTHER'];

function sanitize() {
  for (const name of DROP) delete process.env[name];
}

function ensureDir(dir) {
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
  return dir;
}

function applyDirs({ cacheDir, outputDir }) {
  const dirs = {
    output: ensureDir(outputDir),
    cache: ensureDir(cacheDir),
    artifacts: ensureDir(path.join(cacheDir, 'artifacts')),
    xdg: ensureDir(path.join(cacheDir, 'xdg')),
    tmp: ensureDir(path.join(cacheDir, 'tmp')),
    browsers: path.join(cacheDir, 'ms-playwright'),
    mcp: ensureDir(path.join(outputDir, 'mcp')),
  };
  process.env.XDG_CACHE_HOME = dirs.xdg;
  process.env.TMPDIR = dirs.tmp;
  process.env.PLAYWRIGHT_BROWSERS_PATH = dirs.browsers;
  process.env.PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD = '1';
  // Playwright MCP falls back to the working folder as its only file root (uploads).
  process.chdir(dirs.output);
  return dirs;
}

module.exports = { sanitize, applyDirs, DROP };
