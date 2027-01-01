'use strict';
// lib/modules.js finds the engine's dependencies where the host installed them. The host names them through a link
// (~/.npm-global/ce-browser-engine/current -> the lock's digest), and Node resolves a module to its real path, so a
// module in the folder must count as inside it; one found in a parent folder's node_modules must not (4.4.0 refused
// every module on dev: modules_outside).

const { describe, test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { loadModules, wantedVersions } = require('../lib/modules');

function writePackage(dir, name, version, files) {
  fs.mkdirSync(dir, { recursive: true });
  fs.writeFileSync(path.join(dir, 'package.json'), JSON.stringify({ name, version, main: 'index.js' }));
  for (const file of ['index.js', ...(files || [])]) {
    fs.mkdirSync(path.dirname(path.join(dir, file)), { recursive: true });
    fs.writeFileSync(path.join(dir, file), 'module.exports = {};\n');
  }
}

// A digest folder holding both dependencies at the versions package.json names, and the link to it.
function install(root, { core = true } = {}) {
  const wanted = wantedVersions();
  const modules = path.join(root, 'd6a57cbcd2447e28', 'node_modules');
  writePackage(path.join(modules, '@playwright', 'mcp'), '@playwright/mcp', wanted['@playwright/mcp']);
  if (core)
    writePackage(path.join(modules, 'playwright-core'), 'playwright-core', wanted['playwright-core'],
                 ['lib/coreBundle.js', 'lib/utilsBundle.js']);
  fs.symlinkSync('d6a57cbcd2447e28', path.join(root, 'current'));
  return path.join(root, 'current', 'node_modules');
}

describe('the engine finds its dependencies', () => {
  test('through the host\'s current link', () => {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), 'om-engine-modules-'));
    try {
      const found = loadModules(install(root));
      assert.deepEqual(found.versions, { mcp: wantedVersions()['@playwright/mcp'],
                                         playwright_core: wantedVersions()['playwright-core'] });
    } finally {
      fs.rmSync(root, { recursive: true, force: true });
    }
  });

  test('and refuses one found in a parent folder\'s node_modules, through the link too', () => {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), 'om-engine-modules-'));
    try {
      const modules = install(root, { core: false });
      writePackage(path.join(root, 'node_modules', 'playwright-core'), 'playwright-core',
                   wantedVersions()['playwright-core'], ['lib/coreBundle.js', 'lib/utilsBundle.js']);
      assert.throws(() => loadModules(modules), err => err.code === 'modules_outside');
      assert.throws(() => loadModules(path.join(root, 'd6a57cbcd2447e28', 'node_modules')),
                    err => err.code === 'modules_outside');
    } finally {
      fs.rmSync(root, { recursive: true, force: true });
    }
  });
});
