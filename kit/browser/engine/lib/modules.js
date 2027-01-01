'use strict';
// Finds the engine's dependencies. The host installs them outside any worker-writable folder and
// names that folder with --modules DIR or OM_BROWSER_ENGINE_MODULES; DIR is either the
// node_modules folder itself or the folder `npm ci` ran in. Only for development, when neither is
// given, the engine's own node_modules is used.
//
// Playwright is loaded through @playwright/mcp's own resolution, so the BrowserContext handed to
// createConnection and the one the engine drives come from one Playwright instance.
//
// Both must be the exact versions package.json names. A release promotes the engine's code before it
// installs the dependencies of its lock, and a failed install leaves the previous ones current: the
// engine then refuses to start (modules_missing with mismatch: true, the versions in its diagnostics) rather
// than run new code against other versions. Nothing of a mismatched version is loaded.

const fs = require('node:fs');
const path = require('node:path');
const { createRequire } = require('node:module');

const ENV_NAME = 'OM_BROWSER_ENGINE_MODULES';

function modulesDir(explicit) {
  const given = explicit || process.env[ENV_NAME];
  if (!given) return path.join(__dirname, '..', 'node_modules');
  const resolved = path.resolve(given);
  return path.basename(resolved) === 'node_modules' ? resolved : path.join(resolved, 'node_modules');
}

// The versions this engine's code was written against: package.json's exact dependencies.
function wantedVersions() {
  const manifest = JSON.parse(fs.readFileSync(path.join(__dirname, '..', 'package.json'), 'utf8'));
  return manifest.dependencies || {};
}

function loadModules(explicit) {
  const dir = modulesDir(explicit);
  if (!fs.existsSync(path.join(dir, '@playwright', 'mcp', 'package.json')))
    throw Object.assign(new Error(`@playwright/mcp is not installed in ${dir}`), { code: 'modules_missing' });
  const fromRoot = createRequire(path.join(dir, '..', '.om-browser-engine.js'));
  const mcpEntry = fromRoot.resolve('@playwright/mcp');
  const fromMcp = createRequire(mcpEntry);
  const coreEntry = fromMcp.resolve('playwright-core');
  // A module found in some parent folder's node_modules would be code nobody reviewed. Node resolves a module to its
  // real path, and the host's folder is reached through a link (current -> the lock's digest), so the folder is
  // compared by its real path too.
  const real = fs.realpathSync(dir);
  for (const file of [mcpEntry, coreEntry]) {
    if (!file.startsWith(real + path.sep))
      throw Object.assign(new Error(`${file} resolved outside ${real}`), { code: 'modules_outside' });
  }
  const versions = {
    mcp: JSON.parse(fs.readFileSync(path.join(path.dirname(mcpEntry), 'package.json'), 'utf8')).version,
    playwright_core: JSON.parse(fs.readFileSync(path.join(path.dirname(coreEntry), 'package.json'), 'utf8')).version,
  };
  const wanted = wantedVersions();
  const found = { '@playwright/mcp': versions.mcp, 'playwright-core': versions.playwright_core };
  const differ = Object.keys(found).filter(name => found[name] !== wanted[name]);
  if (differ.length)
    throw Object.assign(new Error(`the dependencies in ${dir} are not the versions this engine needs: ` +
      differ.map(name => `${name} ${found[name]} (package.json: ${wanted[name]})`).join(', ') +
      '; a release installs them (sudo omctl host update apply)'), { code: 'modules_missing', mismatch: true });
  const mcp = fromMcp('@playwright/mcp');
  const playwright = fromMcp('playwright-core');
  const coreBundle = fromMcp('playwright-core/lib/coreBundle');
  const utilsBundle = fromMcp('playwright-core/lib/utilsBundle');
  return { dir, mcp, playwright, coreBundle, utilsBundle, versions };
}

module.exports = { loadModules, modulesDir, wantedVersions, ENV_NAME };
