// Repo-native offline runner for the carried UI checkers (#794, #814, #819).
// Runs the current compact layout and alignment rules with the historical deck checks and
// the carried layout, alignment, hostile-call and sink checks. Chromium stays offline under
// the loopback, redirect, WebSocket, and diagnostic guardrails in harness.mjs.
//
// Usage:
//   node tests/ui/run-checkers.mjs layout --url <http://127.0.0.1:.../harness/kit?fixture=v3.2.1> [--scope kit|template]
//   node tests/ui/run-checkers.mjs layout <deck.html> [--deck-root <dir>]
//   node tests/ui/run-checkers.mjs align --url <http://127.0.0.1:.../harness/kit?fixture=v3.2.1> [--cal]
//   node tests/ui/run-checkers.mjs align <deck.html> [--cal]
//   node tests/ui/run-checkers.mjs escape [--helpers <path>] [--agent-map <path>]
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { basename, dirname, join, resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { compactDeckLayout, compactKitLayout, compactTouchLayout } from './compact-layout.mjs';
import { alignmentCheck } from './align-check.mjs';
import { escapeCheck } from './escape-check.mjs';
import {
  AGENT_MAP_CASES, CARRIED_AGENT_MAP, FIXTURE_VERSION, HERE, REPO_ROOT, STATIC_DIR,
  THEME_TOKENS_PATH, assertLoopbackUrl, assertSameLoopbackOrigin, attachPageDiagnostics,
  assertInformativeTooltips, chromiumExecutable, createGuardedContext, fetchSameOriginBytes, fetchSameOriginText,
  isRegularFile, loadPlaywright, waitForPageReady,
} from './harness.mjs';

const VIEWPORTS_V3 = Object.freeze([
  [3440, 1440], [2560, 1440], [1920, 1080], [1440, 900],
  [1024, 768], [768, 1024], [750, 665], [411, 793], [390, 844],
]);

const FONT_FILE = 'SourceCodeVF-Upright.ttf.woff2';

const EXPECTED_V321_SHARED = Object.freeze({
  'v3.2.1-ui.css': 'c175136b519465755edbf84bc70c92fc72733e5b5aa9fea3fa36f77710d6b9e5',
  'v3.2.1-helpers.js': '100f51b5ee96b231b02f735d2c482c7555d907fb50e65bac20fd892b394e62cf',
  'v3.2.1-icons.svg': '8bd94f8784b8774d3b1fa503d03a8cd2415ce1c6957f7f9d18e30c9bc6a9cdf4',
  'v3.2.1-agent-map.js': '0e02fe6f3f1750d092223e27e1c2a14409c0da1d4ff41345f680b71db85f9a21',
  'v3.2.1-font.css': '97f3ea358183fb40e7801acf9cd4bc6a4e9770b6b326b1611f4bdf7bb9d37949',
  [FONT_FILE]: 'd95dc751b4d82141259f5c00c9838addaadd3b4eac30dd7db4a0da4921d77792',
});
const EXPECTED_V322_HELPERS_SHA = '57ffb52306b31c16c55d41a4889a5132c18edcc97417ed5e439c0ad8b83811f6';
const EXPECTED_V323_SHARED = Object.freeze({
  'v3.2.3-ui.css': 'aea2b8641319d61dbe70d49f42321211a02345e37123726b86728544e4dd6a84',
  'v3.2.3-helpers.js': '0a46b6c88016c7189986c2dd6501b0574ec2d54105e1c638651e962397e99e81',
  'v3.2.3-icons.svg': 'b3fd1a9c84a71e77d93bbc9b68efd2fb90ba1b1c0e5b523d16d50e8137894eea',
  'v3.2.3-agent-map.js': '903b33d878560c48526708b589d97b2233a99988bdff0ac28aa9f57a4246c91f',
  'v3.2.3-font.css': '97f3ea358183fb40e7801acf9cd4bc6a4e9770b6b326b1611f4bdf7bb9d37949',
  'v3.2.3-pages.js': '750011d1aa4bcd45dd97aed03f9df3bb9135c1ab33048db1a02f53fa0529f546',
  [FONT_FILE]: 'd95dc751b4d82141259f5c00c9838addaadd3b4eac30dd7db4a0da4921d77792',
});
const EXPECTED_V324_SHARED = Object.freeze({
  'v3.2.4-pages.js': '822b75b05ccba5af5814fe6b799a8e1a5113f8f0da7ce6cee857d3b8de7e97f6',
});
const EXPECTED_V325_SHARED = Object.freeze({
  'v3.2.5-helpers.js': '61129d7e6798d095d35ae59491e4c84c2f212506107a3e6a00b6966e940f4327',
  'v3.2.5-agent-map.js': '0ea2cc508e2159171db52ea4e6c33db2c6b4da442aaf2886fcd8afc3cb18f583',
  'v3.2.5-icons.svg': '010942b35cf0ac6dc2177e2c5c5eb3f82fbd333e54e9d77f444249cfc0148a3e',
  'v3.2.5-pages.js': 'f426a71399574441a67ce0c51488ba4643da16c752f0c01fddde8d64e516e5ef',
});
const EXPECTED_V326_SHARED = Object.freeze({
  'v3.2.6-ui.css': 'db3ed31eb5771a6cf233b5ae46d71cd28f9fa71a2e2576d9c317867c79e5b525',
});
const BANNED_SINK_WORDS = Object.freeze([
  'innerHTML', 'outerHTML', 'insertAdjacentHTML', 'createContextualFragment', 'DOMParser', 'document.write',
]);
const SITE_NODES_SOURCE = `    nodes(markup) {
      const holder = document.createElement('template');
      holder.innerHTML = markup;
      return holder.content;
    },`;
const SITE_SINK_EXPR = `Object.freeze({\n${SITE_NODES_SOURCE}\n  }).nodes`;

const FONT_SHA = EXPECTED_V321_SHARED[FONT_FILE];

function sha256(buf) {
  return createHash('sha256').update(buf).digest('hex');
}

function parsePinnedHashMap(src, varName) {
  const re = new RegExp(`const ${varName} = \\{([\\s\\S]*?)\\};`);
  const m = src.match(re);
  if (!m) throw new Error(`pinned layout-check.mjs missing ${varName}`);
  const out = {};
  for (const [, k, v] of m[1].matchAll(/'([^']+)':\s*'([0-9a-f]{64})'/g)) {
    out[k] = v;
  }
  if (!Object.keys(out).length) throw new Error(`pinned layout-check.mjs ${varName} parsed empty`);
  return Object.freeze(out);
}

function readPinnedLayoutSpecs() {
  const layoutSrc = readFileSync(join(HERE, 'layout-check.mjs'), 'utf8');
  const allowed = new Set();
  const blockMatch = layoutSrc.match(/const allowedHexes = new Set\(\[([\s\S]*?)\]\);/);
  if (!blockMatch) throw new Error('pinned layout-check.mjs missing allowedHexes set');
  for (const m of blockMatch[1].matchAll(/#[0-9a-fA-F]{6}\b/g)) {
    allowed.add(m[0].toLowerCase());
  }
  if (isRegularFile(THEME_TOKENS_PATH)) {
    const css = readFileSync(THEME_TOKENS_PATH, 'utf8').split(/\[data-profile=/)[0];
    for (const m of css.matchAll(/#[0-9a-fA-F]{6}\b/g)) allowed.add(m[0].toLowerCase());
  }
  const sampleMatch = layoutSrc.match(/const SAMPLE_PICTURE_HEXES = \[([\s\S]*?)\];/);
  if (!sampleMatch) throw new Error('pinned layout-check.mjs missing SAMPLE_PICTURE_HEXES');
  const samplePictureHexes = [...sampleMatch[1].matchAll(/#[0-9a-fA-F]{6}\b/g)].map(m => m[0].toLowerCase());
  return {
    allowedHexes: allowed,
    samplePictureHexes: Object.freeze(samplePictureHexes),
    expectedPrior: parsePinnedHashMap(layoutSrc, 'expectedPrior'),
    expectedSharedPrior: parsePinnedHashMap(layoutSrc, 'expectedSharedPrior'),
  };
}

function hasFlag(argv, name) {
  const flag = '--' + name;
  const prefix = flag + '=';
  return argv.some(a => a === flag || a.startsWith(prefix));
}

function argValue(argv, name, fallback = '') {
  const flag = '--' + name;
  const prefix = flag + '=';
  for (let i = 0; i < argv.length; i++) {
    if (argv[i] === flag) return argv[i + 1] ?? fallback;
    if (argv[i].startsWith(prefix)) return argv[i].slice(prefix.length);
  }
  return fallback;
}

function makeAlignBrowserAdapter(browser, targetUrl, allowedOrigin, allDiagnostics) {
  return {
    async newPage(opts = {}) {
      const originViolations = [];
      const ctx = await createGuardedContext(
        browser,
        allowedOrigin,
        opts,
        { onViolation: msg => originViolations.push(msg) },
      );
      const rawPage = await ctx.newPage();
      const diag = attachPageDiagnostics(rawPage, { originViolations });
      let closed = false;
      const closeGuarded = async () => {
        if (closed) return;
        closed = true;
        allDiagnostics.push(...diag.all());
        await ctx.close();
      };
      return new Proxy(rawPage, {
        get(target, prop, receiver) {
          if (prop === 'goto') {
            return async (_ignoredUrl, gotoOpts = {}) => {
              if (allowedOrigin !== null) {
                assertSameLoopbackOrigin(targetUrl, allowedOrigin, 'align-check target URL');
              }
              try {
                await target.goto(targetUrl, { waitUntil: 'load', timeout: 30000, ...gotoOpts });
                await waitForPageReady(target);
              } catch (err) {
                await closeGuarded();
                throw err;
              }
            };
          }
          if (prop === 'waitForTimeout') {
            return async () => {
              await waitForPageReady(target);
            };
          }
          if (prop === 'locator') {
            return (selector, ...rest) => {
              const loc = target.locator(selector, ...rest);
              if (selector !== '[data-scale="act"]') return loc;
              return new Proxy(loc, {
                get(locTarget, locProp, locReceiver) {
                  if (locProp === 'click') {
                    return async (...clickArgs) => {
                      if (await locTarget.count()) {
                        await locTarget.click(...clickArgs);
                        await waitForPageReady(target);
                      }
                    };
                  }
                  const v = Reflect.get(locTarget, locProp, locReceiver);
                  return typeof v === 'function' ? v.bind(locTarget) : v;
                },
              });
            };
          }
          if (prop === 'close') return closeGuarded;
          const v = Reflect.get(target, prop, receiver);
          return typeof v === 'function' ? v.bind(target) : v;
        },
      });
    },
  };
}

function makeEscapeBrowserAdapter(
  browser,
  { helpersPath = null, helpersContent = null, agentMapPath = null, agentMapContent = null, onSinkCalls = null },
  allDiagnostics,
) {
  return {
    async newPage(opts = {}) {
      const originViolations = [];
      const ctx = await createGuardedContext(
        browser,
        null,
        opts,
        { onViolation: msg => originViolations.push(msg) },
      );
      const rawPage = await ctx.newPage();
      const diag = attachPageDiagnostics(rawPage, { originViolations });
      let closed = false;
      const closeGuarded = async () => {
        if (closed) return;
        closed = true;
        const sinkCalls = await rawPage.evaluate(() => Number(window.__sinkCalls || 0)).catch(() => 0);
        onSinkCalls?.(sinkCalls);
        allDiagnostics.push(...diag.all());
        await ctx.close();
      };
      return new Proxy(rawPage, {
        get(target, prop, receiver) {
          if (prop === 'addScriptTag') {
            return async (scriptOpts = {}) => {
              const p = String(scriptOpts?.path || '');
              if (p.endsWith('-helpers.js')) {
                const res = helpersContent !== null
                  ? await target.addScriptTag({ content: helpersContent })
                  : await target.addScriptTag({ ...scriptOpts, path: helpersPath });
                await target.addScriptTag({
                  content: `window.__sinkCalls = 0; window.__siteSink = ${SITE_SINK_EXPR}; if (window.CEUI && typeof window.CEUI.useSink === 'function') window.CEUI.useSink(m => { window.__sinkCalls++; return window.__siteSink(m); });`,
                });
                return res;
              }
              if (p.endsWith('-agent-map.js')) {
                if (agentMapContent !== null) {
                  return target.addScriptTag({ content: agentMapContent });
                }
                return target.addScriptTag({ ...scriptOpts, path: agentMapPath });
              }
              return target.addScriptTag(scriptOpts);
            };
          }
          if (prop === 'close') return closeGuarded;
          const v = Reflect.get(target, prop, receiver);
          return typeof v === 'function' ? v.bind(target) : v;
        },
      });
    },
  };
}

async function runAlignCheck(browser, targetSpec, { tol = 0.5, shotPath = null } = {}) {
  const isUrl = /^https?:\/\//i.test(String(targetSpec));
  const allowedOrigin = isUrl ? assertLoopbackUrl(targetSpec, 'align-check target URL').origin : null;
  const targetUrl = isUrl ? String(targetSpec) : pathToFileURL(resolve(targetSpec)).href + '?still';
  if (isUrl) assertSameLoopbackOrigin(targetUrl, allowedOrigin, 'align-check target URL');
  const allDiagnostics = [];
  const adapter = makeAlignBrowserAdapter(browser, targetUrl, allowedOrigin, allDiagnostics);
  const res = await alignmentCheck(adapter, isUrl ? 'align-target.html' : resolve(targetSpec), { tol, shotPath });
  if (allDiagnostics.length) {
    res.faults.push(...allDiagnostics.map(d => `diagnostic: ${d}`));
  }
  return { ...res, diagnostics: allDiagnostics };
}

async function runEscapeCheck(
  browser,
  {
    helpersPath = join(STATIC_DIR, 'ce-ui.js'),
    helpersContent = null,
    agentMapPath = CARRIED_AGENT_MAP,
    agentMapContent = null,
  } = {},
) {
  const allDiagnostics = [];
  let sinkCalls = 0;
  const sitePath = join(STATIC_DIR, 'ce-site.js');
  const siteSinkMatches = isRegularFile(sitePath)
    ? readFileSync(sitePath, 'utf8').split(SITE_NODES_SOURCE).length - 1
    : 0;
  const adapter = makeEscapeBrowserAdapter(
    browser,
    { helpersPath, helpersContent, agentMapPath, agentMapContent, onSinkCalls: n => { sinkCalls = n; } },
    allDiagnostics,
  );
  const res = await escapeCheck(adapter, FIXTURE_VERSION);
  const faults = [
    ...res.leaks,
    ...res.errors.map(e => `pageerror: ${e}`),
    ...res.skipped.map(s => `skipped: ${s}`),
    ...allDiagnostics.map(d => `diagnostic: ${d}`),
  ];
  if (siteSinkMatches !== 1) {
    faults.push(`ce-site.js does not hold the audited CESite.nodes sink once (found ${siteSinkMatches})`);
  }
  if (!(sinkCalls > 0)) {
    faults.push(`escape check recorded ${sinkCalls} CESite.nodes sink calls (expected > 0)`);
  }
  // The 40 recorded markup helpers expose 375 argument paths to five hostile values each.
  if (res.markup < 40 || res.calls < 1875 || !res.map || res.map.draws < 5) {
    faults.push(
      `escape check ran thin: ${res.markup} helpers with markup, ${res.calls} calls, ${res.map ? res.map.draws : 0} map draws`,
    );
  }
  return { ...res, sinkCalls, diagnostics: allDiagnostics, faults };
}

async function cmdAlign(argv) {
  const urlFlag = argValue(argv, 'url', '');
  const positional = argv.find((a, i) => !a.startsWith('--') && (i === 0 || !['--url'].includes(argv[i - 1])));
  const target = urlFlag || positional;
  if (!target) {
    console.error(`usage: node tests/ui/run-checkers.mjs align --url <http://127.0.0.1:.../harness/kit?fixture=${FIXTURE_VERSION}> | <deck.html>`);
    return 2;
  }
  if (urlFlag || /^https?:\/\//i.test(target)) {
    try { assertLoopbackUrl(target, 'align-check target URL'); }
    catch (err) { console.error(err.message); return 2; }
  }
  const { chromium } = loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  try {
    const res = await runAlignCheck(browser, target);
    console.log(res.table.map(t => `${(t.component + ' · ' + t.pointer).padEnd(34)} ${String(t.controls).padStart(4)} controls  max ${String(t.maxOffsetPx).padStart(6)} px  ${t.worst}`).join('\n'));
    if (argv.includes('--cal')) {
      console.log(res.calibration.map(c => `${c.label.padEnd(36)} model ${String(c.model).padStart(6)} pixels ${String(c.pixels).padStart(6)} ink ${c.inkHeight} (${c.rows} rows)`).join('\n'));
    }
    console.log(JSON.stringify(res.counts, null, 1));
    if (res.faults.length) {
      console.log(`${res.faults.length} faults:\n${res.faults.slice(0, 80).join('\n')}`);
      return 1;
    }
    console.log('alignment: no control is more than 0.5 px off its centre line');
    return 0;
  } finally {
    await browser.close();
  }
}

async function cmdEscape(argv) {
  if (hasFlag(argv, 'version')) {
    console.error(`unsupported --version flag (runner is pinned to ${FIXTURE_VERSION})`);
    return 2;
  }
  const helpersPath = resolve(argValue(argv, 'helpers', join(STATIC_DIR, 'ce-ui.js')));
  const agentMapPath = resolve(argValue(argv, 'agent-map', CARRIED_AGENT_MAP));
  if (!isRegularFile(helpersPath)) {
    console.error(`missing helpers file: ${helpersPath}`);
    return 2;
  }
  if (!isRegularFile(agentMapPath)) {
    console.error(`missing agent-map file: ${agentMapPath}`);
    return 2;
  }
  const { chromium } = loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  try {
    const res = await runEscapeCheck(browser, { helpersPath, agentMapPath });
    console.log(JSON.stringify({
      version: res.version,
      helpers: res.helpers,
      markup: res.markup,
      calls: res.calls,
      threw: res.threw,
      leaks: res.leaks.length,
      sinkCalls: res.sinkCalls,
      map: res.map,
      skipped: res.skipped,
      errors: res.errors,
      diagnostics: res.diagnostics,
      faults: res.faults.slice(0, 60),
    }, null, 1));
    return res.faults.length ? 1 : 0;
  } finally {
    await browser.close();
  }
}

async function cmdLayout(argv) {
  const urlFlag = argValue(argv, 'url', '');
  const deckRootFlag = argValue(argv, 'deck-root', '');
  const scope = argValue(argv, 'scope', 'kit');
  const positional = argv.find((a, i) => !a.startsWith('--') && (i === 0 || !['--url', '--deck-root', '--scope'].includes(argv[i - 1])));
  const deckMode = !urlFlag && Boolean(positional) && !/^https?:\/\//i.test(positional);
  const targetArg = urlFlag || positional;

  if (!targetArg || !['kit', 'template'].includes(scope)) {
    console.error(`usage: node tests/ui/run-checkers.mjs layout --url <http://127.0.0.1:.../harness/kit?fixture=${FIXTURE_VERSION}> [--scope kit|template] | <deck.html> [--deck-root <dir>]`);
    return 2;
  }

  const { allowedHexes, samplePictureHexes, expectedPrior, expectedSharedPrior } = readPinnedLayoutSpecs();

  let allowedOrigin = null;
  let targetPath = null;
  let deckRoot = null;
  let deckHtml = null;
  let deckVersion = FIXTURE_VERSION;
  let sidecarHashes = null;

  if (!deckMode) {
    try { allowedOrigin = assertLoopbackUrl(targetArg, 'layout-check --url').origin; }
    catch (err) { console.error(err.message); return 2; }
  } else {
    targetPath = resolve(targetArg);
    const targetDir = dirname(targetPath);
    deckRoot = deckRootFlag
      ? resolve(deckRootFlag)
      : (basename(targetDir) === 'versions' ? dirname(targetDir) : targetDir);
    for (const [verFile, expSha] of Object.entries(expectedPrior)) {
      const sidecar = join(deckRoot, 'versions', verFile);
      if (!isRegularFile(sidecar)) {
        console.error(`missing pinned deck sidecar: ${sidecar}`);
        return 1;
      }
      const gotSha = sha256(readFileSync(sidecar));
      if (gotSha !== expSha) {
        console.error(`pinned deck sidecar SHA-256 mismatch for ${sidecar}: got ${gotSha}, expected ${expSha}`);
        return 1;
      }
    }
    for (const [sharedFile, expSha] of Object.entries(expectedSharedPrior)) {
      const sidecar = join(deckRoot, 'shared', sharedFile);
      if (!isRegularFile(sidecar)) {
        console.error(`missing pinned prior shared sidecar: ${sidecar}`);
        return 1;
      }
      const gotSha = sha256(readFileSync(sidecar));
      if (gotSha !== expSha) {
        console.error(`pinned prior shared sidecar SHA-256 mismatch for ${sidecar}: got ${gotSha}, expected ${expSha}`);
        return 1;
      }
    }
    deckHtml = readFileSync(targetPath, 'utf8');
    const sharedPins = [[FIXTURE_VERSION, Object.entries(EXPECTED_V321_SHARED)]];
    sidecarHashes = {
      priorDecks: Object.keys(expectedPrior).length,
      priorShared: Object.keys(expectedSharedPrior).length,
      v321Shared: Object.keys(EXPECTED_V321_SHARED).length,
    };
    if (basename(targetPath) === 'v3.2.6.html' || deckHtml.includes('<title>dev-renovation · Design v3.2.6</title>')) {
      deckVersion = 'v3.2.6';
      const expectedV325 = Object.entries(EXPECTED_V325_SHARED);
      const expectedV326 = Object.entries(EXPECTED_V326_SHARED);
      sharedPins.push(['v3.2.5', expectedV325], [deckVersion, expectedV326]);
      sidecarHashes.v325Shared = expectedV325.length;
      sidecarHashes.v326Shared = expectedV326.length;
    } else if (basename(targetPath) === 'v3.2.4.html' || deckHtml.includes('<title>dev-renovation · Design v3.2.4</title>')) {
      deckVersion = 'v3.2.4';
      const expectedV323 = Object.entries(EXPECTED_V323_SHARED);
      const expectedV324 = Object.entries(EXPECTED_V324_SHARED);
      sharedPins.push(['v3.2.3', expectedV323], [deckVersion, expectedV324]);
      sidecarHashes.v323Shared = expectedV323.length;
      sidecarHashes.v324Shared = expectedV324.length;
    } else if (basename(targetPath) === 'v3.2.3.html' || deckHtml.includes('<title>dev-renovation · Design v3.2.3</title>')) {
      deckVersion = 'v3.2.3';
      const expectedCurrent = Object.entries(EXPECTED_V323_SHARED);
      sharedPins.push([deckVersion, expectedCurrent]);
      sidecarHashes.v323Shared = expectedCurrent.length;
    } else if (basename(targetPath) === 'v3.2.2.html' || deckHtml.includes('<title>dev-renovation · Design v3.2.2</title>')) {
      deckVersion = 'v3.2.2';
      const expectedCurrent = Object.entries(EXPECTED_V321_SHARED).map(([file, digest]) => [
        file.replace(/^v3\.2\.1-/, 'v3.2.2-'),
        file === 'v3.2.1-helpers.js' ? EXPECTED_V322_HELPERS_SHA : digest,
      ]);
      sharedPins.push([deckVersion, expectedCurrent]);
      sidecarHashes.v322Shared = expectedCurrent.length;
    }
    for (const [version, pins] of sharedPins) {
      for (const [file, expected] of pins) {
        const sidecar = join(deckRoot, 'shared', file);
        if (!isRegularFile(sidecar)) {
          console.error(`missing pinned ${version} shared sidecar: ${sidecar}`);
          return 1;
        }
        const actual = sha256(readFileSync(sidecar));
        if (actual !== expected) {
          console.error(`pinned ${version} shared sidecar SHA-256 mismatch for ${sidecar}: got ${actual}, expected ${expected}`);
          return 1;
        }
      }
    }
  }

  const currentDeck = deckMode && deckVersion === 'v3.2.6';
  const targetUrl = deckMode ? pathToFileURL(targetPath).href + '?still' : targetArg;
  const htmlText = deckMode ? deckHtml : await fetchSameOriginText(targetUrl, allowedOrigin);

  // Collect served (URL mode) or verified deck-shared (deck mode) sources through the L3 guard.
  let cssText = '';
  let helpersText = '';
  let agentMapText = '';
  let fontCssText = '';
  let fontBytes = null;
  let engineSource = 'deck-shared';
  const preFaults = [];

  if (!deckMode) {
    const fontCssMatch = htmlText.match(/<link[^>]+href="([^"]*ce-font\.css)"/);
    const cssMatch = htmlText.match(/<link[^>]+href="([^"]*ce-ui\.css)"/);
    const jsMatch = htmlText.match(/<script[^>]+src="([^"]*ce-ui\.js)"/);
    const amMatch = htmlText.match(/<script[^>]+src="([^"]*ce-agent-map\.js)"/);
    if (!cssMatch) {
      preFaults.push('layout URL page does not load ce-ui.css');
    } else {
      cssText = await fetchSameOriginText(new URL(cssMatch[1], targetUrl).href, allowedOrigin);
    }
    if (!jsMatch) {
      preFaults.push('layout URL page does not load ce-ui.js');
    } else {
      helpersText = await fetchSameOriginText(new URL(jsMatch[1], targetUrl).href, allowedOrigin);
    }
    if (!fontCssMatch) {
      preFaults.push('C23 layout URL page does not load ce-font.css');
    } else {
      const fontCssUrl = new URL(fontCssMatch[1], targetUrl).href;
      fontCssText = await fetchSameOriginText(fontCssUrl, allowedOrigin);
      const fontUrlMatch = fontCssText.match(/url\(["']?([^"')]+SourceCodeVF-Upright\.ttf\.woff2)["']?\)/);
      if (fontUrlMatch) {
        fontBytes = await fetchSameOriginBytes(new URL(fontUrlMatch[1], fontCssUrl).href, allowedOrigin);
      }
    }
    if (amMatch) {
      agentMapText = await fetchSameOriginText(new URL(amMatch[1], targetUrl).href, allowedOrigin);
      engineSource = 'served';
    } else if (scope === 'template') {
      agentMapText = readFileSync(CARRIED_AGENT_MAP, 'utf8');
      engineSource = 'carried';
    } else {
      preFaults.push('layout URL kit page does not load ce-agent-map.js');
    }
  } else {
    const sharedDir = join(deckRoot, 'shared');
    const sharedVersion = deckVersion === 'v3.2.4' ? 'v3.2.3' : deckVersion;
    cssText = readFileSync(join(sharedDir, `${currentDeck ? deckVersion : sharedVersion}-ui.css`), 'utf8');
    helpersText = readFileSync(join(sharedDir, `${currentDeck ? 'v3.2.5' : sharedVersion}-helpers.js`), 'utf8');
    agentMapText = readFileSync(join(sharedDir, `${currentDeck ? 'v3.2.5' : sharedVersion}-agent-map.js`), 'utf8');
    fontCssText = readFileSync(join(sharedDir, `${currentDeck ? 'v3.2.3' : sharedVersion}-font.css`), 'utf8');
    fontBytes = readFileSync(join(sharedDir, FONT_FILE));
  }

  const historicalCss = [EXPECTED_V321_SHARED['v3.2.1-ui.css'], EXPECTED_V323_SHARED['v3.2.3-ui.css']];
  const compact = deckMode ? currentDeck : !historicalCss.includes(sha256(cssText));
  if (currentDeck) {
    const siteSink = htmlText.split(SITE_NODES_SOURCE).length - 1;
    if (siteSink !== 1 || !htmlText.includes('useSink(DECK_SITE.nodes);')) {
      preFaults.push('v3.2.6 deck must register its one audited CESite.nodes sink');
    }
  }

  // Hex audit (deck mode enforces the upstream sample-pictures comment fence for PIC SVG colours).
  const hexesInSource = new Set();
  if (deckMode) {
    const picA = htmlText.indexOf('/* sample-pictures:start */');
    const picB = htmlText.indexOf('/* sample-pictures:end */');
    if (!(picA > 0 && picB > picA && htmlText.indexOf('/* sample-pictures:start */', picA + 1) < 0)) {
      preFaults.push('the sample pictures are not marked once by /* sample-pictures:start */ … /* sample-pictures:end */');
    } else {
      const picBlock = htmlText.slice(picA, picB);
      const outsidePics = htmlText.slice(0, picA) + htmlText.slice(picB);
      if (!/^\/\* sample-pictures:start \*\/\s*const PIC = \{/.test(picBlock)
          || /[^.\w](style|class|color|background)\s*[:=]\s*["'`]?#/.test(picBlock.replace(/<svg[\s\S]*?<\/svg>/g, ''))) {
        preFaults.push('the sample-pictures block holds something other than the PIC picture sources');
      }
      const sampleSet = new Set(samplePictureHexes);
      for (const h of samplePictureHexes) {
        if (outsidePics.toLowerCase().includes(h)) {
          preFaults.push(`sample picture colour ${h} is used outside the sample pictures`);
        }
      }
      for (const m of picBlock.matchAll(/#[0-9a-fA-F]{6}\b/g)) {
        const h = m[0].toLowerCase();
        if (!allowedHexes.has(h) && !sampleSet.has(h)) {
          preFaults.push(`sample picture uses unlisted colour ${h}`);
        }
      }
      for (const text of [cssText, outsidePics]) {
        for (const m of text.matchAll(/#[0-9a-fA-F]{6}\b/g)) hexesInSource.add(m[0].toLowerCase());
      }
    }
  } else {
    for (const text of [cssText, htmlText]) {
      for (const m of text.matchAll(/#[0-9a-fA-F]{6}\b/g)) hexesInSource.add(m[0].toLowerCase());
    }
  }
  const unlistedHexes = [...hexesInSource].filter(h => !allowedHexes.has(h));

  const { chromium } = loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  const summary = {
    mode: deckMode ? 'deck' : 'url',
    scope,
    ...(sidecarHashes ? { sidecarHashes } : {}),
    hexesAudited: hexesInSource.size,
    unlistedHexes: unlistedHexes.length,
    d32GroupsChecked: 0,
    hitAreas44VerifiedD29: 0,
    lrowButtonsSkippedD19: 0,
    d45AlignedRowsChecked: 0,
    d12PairsChecked: 0,
    v3: {},
    diagnostics: null,
    v31: {},
    v321: {},
    v323: {},
  };

  try {
    const originViolations = [];
    const ctx = await createGuardedContext(
      browser,
      allowedOrigin,
      { viewport: compact && deckMode ? { width: 1440, height: 900 } : { width: 1600, height: 1000 }, colorScheme: 'dark', reducedMotion: currentDeck ? 'no-preference' : 'reduce' },
      { onViolation: msg => originViolations.push(msg) },
    );
    let page;
    let diag;
    try {
      page = await ctx.newPage();
      diag = attachPageDiagnostics(page, { originViolations });
      if (!deckMode) assertSameLoopbackOrigin(targetUrl, allowedOrigin, 'layout-check target URL');
      await page.goto(targetUrl, { waitUntil: 'load', timeout: 30000 });
      await waitForPageReady(page);
      if (await page.locator('[data-scale="act"]').count()) {
        await page.locator('[data-scale="act"]').click();
        await waitForPageReady(page);
      }

      const faults = [...preFaults];
      if (deckMode && compact) {
        const kitChecked = await page.evaluate(async () => {
          const frames = window.devRenovation.kitCheck();
          // Actual-size placement can change the cells after the deck's first fit-scale pass.
          await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
          for (const vp of document.querySelectorAll('#app .vp[data-touch]')) vp._hitCells?.();
          await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
          return frames;
        });
        const compactDeck = await compactDeckLayout(page, { css: cssText, engine: agentMapText, html: htmlText, kitChecked });
        summary.v325 = compactDeck.counts;
        faults.push(...compactDeck.faults);
      }
      if (unlistedHexes.length) {
        faults.push(`unlisted hexes (${unlistedHexes.length}): ${unlistedHexes.slice(0, 20).join(', ')}`);
      }

      // 1. Core layout (D12, D19 skipping .lrow, D29 touch hit areas with overflow/scrollport clipping, D32, D34/D52, D45)
      const core = await page.evaluate(compact => {
        const faults = [];
        const visible = el => {
          if (!el) return false;
          const cs = getComputedStyle(el);
          if (cs.display === 'none' || cs.visibility === 'hidden') return false;
          const r = el.getBoundingClientRect();
          return r.width > 0.5 && r.height > 0.5;
        };
        const lum = rgb => {
          const m = rgb.match(/[\d.]+/g);
          if (!m) return 0;
          const [r, g, b] = m.slice(0, 3).map(v => {
            const c = Number(v) / 255;
            return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
          });
          return 0.2126 * r + 0.7152 * g + 0.0722 * b;
        };
        const contrast = (fg, bg) => {
          const l1 = lum(fg), l2 = lum(bg);
          return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
        };
        // Measures actual touch hit height through control overflow and scrollports (#780),
        // rejecting pointer-inert ::after and clipping ancestors while allowing scrolled items
        // to be brought into view up to their scrollport height.
        const touchHeight = el => {
          const box = el.getBoundingClientRect();
          const style = getComputedStyle(el);
          const after = getComputedStyle(el, '::after');
          const clipHeight = (top, bottom, firstClipper) => {
            for (let ancestor = firstClipper; ancestor && !ancestor.matches('.vp'); ancestor = ancestor.parentElement) {
              const { overflowY } = getComputedStyle(ancestor);
              if (!['auto', 'scroll', 'hidden', 'clip'].includes(overflowY)) continue;
              const edge = ancestor.getBoundingClientRect().top + ancestor.clientTop;
              const end = edge + ancestor.clientHeight;
              if ((overflowY === 'auto' || overflowY === 'scroll') && (top < edge || bottom > end)) {
                const overflow = top < edge ? top - edge : Math.min(bottom - end, top - edge);
                const scroll = Math.max(0, Math.min(ancestor.scrollTop + overflow, ancestor.scrollHeight - ancestor.clientHeight));
                top += ancestor.scrollTop - scroll;
                bottom += ancestor.scrollTop - scroll;
              }
              top = Math.max(top, edge);
              bottom = Math.min(bottom, end);
            }
            return Math.max(0, bottom - top);
          };
          const rangeThumbH = el.matches('.rng2-track input[type="range"]')
            ? parseFloat(getComputedStyle(el, '::-webkit-slider-thumb').height) || 0
            : 0;
          const ownHeight = (style.pointerEvents === 'none' && !(rangeThumbH > 0))
            ? 0
            : clipHeight(box.top, box.bottom, el.parentElement);
          if (
            after.content === 'none' || after.content === 'normal' || after.position !== 'absolute'
            || after.display === 'none' || after.visibility !== 'visible' || after.pointerEvents === 'none'
          ) {
            return ownHeight;
          }
          const height = parseFloat(after.height);
          const inset = parseFloat(after.top);
          if (!(height > 0 && parseFloat(after.width) > 0) || !Number.isFinite(inset)) return ownHeight;
          const transform = after.transform === 'none' ? new DOMMatrixReadOnly() : new DOMMatrixReadOnly(after.transform);
          const top = box.top + parseFloat(style.borderTopWidth) + inset + transform.m42 - el.scrollTop;
          return Math.max(ownHeight, clipHeight(top, top + height, el));
        };

        const AMBER_RGB = 'rgb(229, 192, 123)';
        let d32GroupsChecked = 0;
        let hitAreas44D29 = 0;
        let lrowButtonsSkippedD19 = 0;
        let d45AlignedRowsChecked = 0;
        let d12PairsChecked = 0;

        for (const frame of document.querySelectorAll('#app [data-frame]')) {
          const fid = frame.dataset.frame;
          const vp = frame.querySelector('.vp');
          if (!vp) continue;
          const isBefore = frame.dataset.d32Before === 'true';
          const isTouchVp = vp.classList.contains('w-411') || vp.classList.contains('w-750') || vp.hasAttribute('data-touch');
          if (vp.scrollWidth > vp.clientWidth + 1) {
            faults.push(`${fid}: sideways overflow (${vp.scrollWidth} > ${vp.clientWidth})`);
          }
          if (isBefore) continue;

          for (const el of vp.querySelectorAll('.brand-btn')) {
            if (!visible(el)) continue;
            const cs = getComputedStyle(el);
            // D52 recorded exception: white bold text on Telegram blue (#26a5e4)
            const d52 = el.matches('.brand-btn[data-identity="telegram"]')
              && cs.color === 'rgb(255, 255, 255)'
              && cs.backgroundColor === 'rgb(38, 165, 228)'
              && Number(cs.fontWeight) >= 700;
            if (d52) continue;
            const ratio = contrast(cs.color, cs.backgroundColor);
            if (ratio < 4.5) faults.push(`${fid}: D34 WCAG FAIL on "${(el.innerText || '').trim()}" (${ratio.toFixed(2)}:1 < 4.5:1)`);
          }

          for (const grp of vp.querySelectorAll('[data-d32-group]')) {
            d32GroupsChecked++;
            let amberInGroup = 0;
            for (const el of grp.querySelectorAll('*')) {
              if (!visible(el)) continue;
              const cs = getComputedStyle(el);
              if (cs.color === AMBER_RGB || cs.backgroundColor === 'rgb(31, 26, 12)' || cs.backgroundColor === AMBER_RGB) amberInGroup++;
            }
            if (amberInGroup > 1) faults.push(`${fid}/${grp.dataset.d32Group}: D32 violation — ${amberInGroup} amber elements in group (max 1)`);
          }

          for (const btn of vp.querySelectorAll('button')) {
            if (!visible(btn) || btn.closest('.tmap')) continue;
            const r = btn.getBoundingClientRect();
            const label = (btn.innerText || btn.getAttribute('aria-label') || '').trim();
            if (!label) faults.push(`${fid}: unnamed button`);
            if (isTouchVp && !compact) {
              const hitH = touchHeight(btn);
              if (hitH > r.height + 0.5) hitAreas44D29++;
              if (!btn.closest('.br-drawer, .data-row') && hitH < 43.5) {
                faults.push(`${fid}: Fold touch hit height ${hitH.toFixed(1)}px < 44px on "${label}"`);
              }
            }
            if (btn.closest('.ph-dock') || btn.matches('.utb-ctl-dd, .ver-chip-btn, [role="combobox"], [role="option"]')) continue;
            // v3.2 (G1): a list row is a full-width button by design, so D19 skips .lrow
            if (btn.matches('.lrow')) {
              lrowButtonsSkippedD19++;
              continue;
            }
            const cs = getComputedStyle(btn);
            const gap = parseFloat(cs.columnGap) || parseFloat(cs.gap) || 0;
            let contentW = 0;
            let visCount = 0;
            for (const node of btn.childNodes) {
              if (node.nodeType === 3) {
                const t = node.textContent.trim();
                if (!t) continue;
                const rng = document.createRange();
                rng.selectNodeContents(node);
                const nr = rng.getBoundingClientRect();
                if (nr.width > 0.5) { contentW += nr.width; visCount++; }
              } else if (node.nodeType === 1) {
                const er = node.getBoundingClientRect();
                if (er.width > 0.5 && er.height > 0.5) { contentW += er.width; visCount++; }
              }
            }
            if (visCount > 1) contentW += gap * (visCount - 1);
            const isMin = (isTouchVp && r.width <= 45) || (!isTouchVp && r.width <= 37);
            if (!isMin && r.width - contentW > 25.5) {
              faults.push(`${fid}: D19 oversized button "${label}" (${r.width.toFixed(1)}px vs ${contentW.toFixed(1)}px)`);
            }
          }

          for (const band of vp.querySelectorAll('.wait-band-h, .prev-grid')) {
            const cards = [...band.children].filter(visible);
            if (cards.length >= 2) {
              const rows = [];
              for (const c of cards) {
                const top = c.getBoundingClientRect().top;
                let row = rows.find(rr => Math.abs(rr.top - top) < 8);
                if (!row) { row = { top, cards: [] }; rows.push(row); }
                row.cards.push(c);
              }
              for (const row of rows) {
                if (row.cards.length < 2) continue;
                const acts = row.cards.map(c => c.querySelector(':scope > .brand-btn, :scope > .wait-act, :scope > .card-open-btn')).filter(visible);
                if (acts.length >= 2) {
                  d45AlignedRowsChecked++;
                  const ys = acts.map(a => a.getBoundingClientRect().bottom);
                  if (Math.max(...ys) - Math.min(...ys) > 2.5) {
                    faults.push(`${fid}: D45 waiting-card actions do not share one bottom line`);
                  }
                }
              }
            }
          }

          for (const pair of vp.querySelectorAll('[data-check-pair]')) {
            const kids = [...pair.children].filter(visible);
            if (kids.length < 2) continue;
            // v3.2.3: D12 applies to side-by-side pairs; stacked pairs (one column below 900 px) are skipped
            const t0 = kids[0].getBoundingClientRect().top;
            if (!kids.slice(1).some(c => Math.abs(c.getBoundingClientRect().top - t0) < 2)) continue;
            d12PairsChecked++;
            const hs = kids.map(c => c.getBoundingClientRect().height);
            if (Math.max(...hs) - Math.min(...hs) > 2) {
              faults.push(`${fid}/${pair.dataset.checkPair}: D12 paired panel heights differ (${hs.map(h => h.toFixed(1)).join(' vs ')})`);
            }
          }
          // v3.2.3 D47: typed word DRAINED is an instruction part after the apply command (no button, no field)
          if (fid === '7.4-411' || fid === '7.4-1440') {
            const insts = [...frame.querySelectorAll('[data-part="instruction"]')];
            const pInst = insts.find(p => !p.querySelector('.typed-w'));
            const cmds = [...frame.querySelectorAll('[data-part="command"]')];
            const pCmd = cmds.find(c => /\bapply\b/.test(c.innerText)) || cmds[0];
            const pPr = frame.querySelector('[data-part="prompt"]');
            const typed = insts.filter(p => p.querySelector('.typed-w') && p.innerText.includes('DRAINED'));
            const tw = typed[0];
            if (!pInst || !pCmd || !pPr || !tw) {
              faults.push(`D47 violation: ${fid} missing one of instruction/command/prompt/typed-word instruction`);
            } else {
              if (typed.length !== 1) faults.push(`D47 violation: ${fid} ${typed.length} instruction parts carry the typed word; one does`);
              if (pInst.querySelector('button')) faults.push(`D47 violation: ${fid} instruction part must not have a Copy button`);
              if (tw.querySelector('button, [role="button"], a')) faults.push(`D47 violation: ${fid} typed word DRAINED must never have a button`);
              if (tw.querySelector('input, textarea, [contenteditable]')) faults.push(`D47 violation: ${fid} typed word DRAINED must never be pre-filled`);
              if (tw.querySelector('.typed-w').textContent.trim() !== 'DRAINED') faults.push(`D47 violation: ${fid} the typed word part does not say DRAINED`);
              if (tw.dataset.part !== 'instruction' || tw.closest('[data-part="command"]')) faults.push(`D47 violation: ${fid} the typed word is not an instruction part of its own`);
              if (tw.previousElementSibling !== pCmd) faults.push(`D47 violation: ${fid} the typed word part does not follow the apply command`);
              if (frame.querySelector('[data-part="command"] .typed-word-callout, [data-part="command"] .typed-w')) faults.push(`D47 violation: ${fid} a command part still carries the typed word`);
              if (!pCmd.querySelector('button') || ![...pCmd.querySelectorAll('button')].some(b => b.innerText.includes('Copy command'))) faults.push(`D47 violation: ${fid} the apply command lost "Copy command"`);
            }
          }
        }
        return { faults, d32GroupsChecked, hitAreas44D29, lrowButtonsSkippedD19, d45AlignedRowsChecked, d12PairsChecked };
      }, compact);
      faults.push(...core.faults);
      summary.d32GroupsChecked = core.d32GroupsChecked;
      summary.hitAreas44VerifiedD29 = core.hitAreas44D29;
      summary.lrowButtonsSkippedD19 = core.lrowButtonsSkippedD19;
      summary.d45AlignedRowsChecked = core.d45AlignedRowsChecked;
      summary.d12PairsChecked = core.d12PairsChecked;

      // 1b. V1-V4, D49, and Agent Map checks (restored from train layout-check.mjs for both URL and deck modes)
      const v3Res = await page.evaluate(({ VPH, compact }) => {
        const faults = [];
        const n = {
          frames: 0, elements: 0, texts: 0, controls: 0, touchTargets: 0,
          d49Bars: 0, d49Bodies: 0, d49BeforeCaught: 0, maps: 0, mapNodes: 0, mapEdges: 0,
        };
        const ovCache = new WeakMap();
        const ov = el => {
          let v = ovCache.get(el);
          if (!v) {
            const cs = getComputedStyle(el);
            v = { x: cs.overflowX, y: cs.overflowY };
            ovCache.set(el, v);
          }
          return v;
        };
        const clip = (r, el, stop) => {
          let x1 = r.left, y1 = r.top, x2 = r.right, y2 = r.bottom, clipper = null, scroller = false;
          for (let p = el.parentElement; p && p !== stop; p = p.parentElement) {
            const o = ov(p);
            if (o.x === 'visible' && o.y === 'visible') continue;
            const pr = p.getBoundingClientRect();
            let cut = false;
            if (o.x !== 'visible') {
              if (pr.left > x1 + 0.5 || pr.right < x2 - 0.5) cut = true;
              x1 = Math.max(x1, pr.left);
              x2 = Math.min(x2, pr.right);
            }
            if (o.y !== 'visible') {
              if (pr.top > y1 + 0.5 || pr.bottom < y2 - 0.5) cut = true;
              y1 = Math.max(y1, pr.top);
              y2 = Math.min(y2, pr.bottom);
            }
            if (cut && !clipper) {
              clipper = p;
              scroller = /auto|scroll/.test(o.x + o.y);
            }
          }
          return { x1, y1, x2, y2, w: Math.max(0, x2 - x1), h: Math.max(0, y2 - y1), clipper, scroller };
        };
        const touchHeight = el => {
          const box = el.getBoundingClientRect();
          const style = getComputedStyle(el);
          const after = getComputedStyle(el, '::after');
          const clipHeight = (top, bottom, firstClipper) => {
            for (let ancestor = firstClipper; ancestor && !ancestor.matches('.vp'); ancestor = ancestor.parentElement) {
              const { overflowY } = getComputedStyle(ancestor);
              if (!['auto', 'scroll', 'hidden', 'clip'].includes(overflowY)) continue;
              const edge = ancestor.getBoundingClientRect().top + ancestor.clientTop;
              const end = edge + ancestor.clientHeight;
              if ((overflowY === 'auto' || overflowY === 'scroll') && (top < edge || bottom > end)) {
                const overflow = top < edge ? top - edge : Math.min(bottom - end, top - edge);
                const scroll = Math.max(0, Math.min(ancestor.scrollTop + overflow, ancestor.scrollHeight - ancestor.clientHeight));
                top += ancestor.scrollTop - scroll;
                bottom += ancestor.scrollTop - scroll;
              }
              top = Math.max(top, edge);
              bottom = Math.min(bottom, end);
            }
            return Math.max(0, bottom - top);
          };
          const rangeThumbH = el.matches('.rng2-track input[type="range"]')
            ? parseFloat(getComputedStyle(el, '::-webkit-slider-thumb').height) || 0
            : 0;
          const ownHeight = (style.pointerEvents === 'none' && !(rangeThumbH > 0))
            ? 0
            : clipHeight(box.top, box.bottom, el.parentElement);
          if (
            after.content === 'none' || after.content === 'normal' || after.position !== 'absolute'
            || after.display === 'none' || after.visibility !== 'visible' || after.pointerEvents === 'none'
          ) {
            return ownHeight;
          }
          const height = parseFloat(after.height);
          const inset = parseFloat(after.top);
          if (!(height > 0 && parseFloat(after.width) > 0) || !Number.isFinite(inset)) return ownHeight;
          const transform = after.transform === 'none' ? new DOMMatrixReadOnly() : new DOMMatrixReadOnly(after.transform);
          const top = box.top + parseFloat(style.borderTopWidth) + inset + transform.m42 - el.scrollTop;
          return Math.max(ownHeight, clipHeight(top, top + height, el));
        };
        const shown = el => el.checkVisibility({ checkOpacity: false, checkVisibilityCSS: true })
          && !(el.closest('details:not([open])') && !el.closest('summary'));
        const STATE = /\b(connecting|connected|reconnecting|disconnected|offline|live|updating|updated|stale|stopped|paused|working|waiting|failed|idle|starting|loading)\b/gi;
        const words = t => (t.match(STATE) || []).map(w => w.toLowerCase());
        // v3.2.3: the date picker's calendar is a popover over the page (C6), like the select's list
        const OVERLAY = '.menu, .t-sel-list, .t-date-cal, .ver-pop, .dlg, .drw, .am-sheet, .tip, .kbd-mock, .scrim, .inbox';

        for (const frame of document.querySelectorAll('#app [data-frame]')) {
          const vp = frame.querySelector('.vp');
          if (!vp) continue;
          const fid = frame.dataset.frame;
          const W = +vp.dataset.w;
          const touch = vp.hasAttribute('data-touch');
          const vr = vp.getBoundingClientRect();
          n.frames++;
          if (vp.scrollWidth > vp.clientWidth + 1) {
            faults.push(`${fid}: V1 frame scrolls sideways (${vp.scrollWidth} > ${vp.clientWidth})`);
          }
          if (W && Math.abs(vr.width - W) > 1) {
            faults.push(`${fid}: frame is ${vr.width}px wide, expected ${W}`);
          }
          // V1 + V2
          for (const el of vp.querySelectorAll('*')) {
            if (el instanceof SVGElement && el.tagName !== 'svg') continue;
            if (!shown(el) || el.closest('.fold-line')) continue;
            const r = el.getBoundingClientRect();
            if (r.width < 0.5 || r.height < 0.5) continue;
            n.elements++;
            const o = ov(el);
            if (/auto|scroll/.test(o.x) && el.scrollWidth > el.clientWidth + 1 && !el.matches('.tbl-wrap, .chart-dt-wrap')) {
              faults.push(`${fid}: V1 sideways scroll outside a data table on <${el.tagName.toLowerCase()} class="${el.className}">`);
            }
            const c = clip(r, el, vp);
            if (c.w > 0.5 && c.h > 0.5 && (c.x2 > vr.right + 1 || c.x1 < vr.left - 1)) {
              faults.push(`${fid}: V1 <${el.tagName.toLowerCase()} class="${(el.className.baseVal ?? el.className).slice(0, 40)}"> leaves the frame by ${Math.max(c.x2 - vr.right, vr.left - c.x1).toFixed(1)}px`);
            }
            const tn = [...el.childNodes].filter(x => x.nodeType === 3 && x.textContent.trim());
            if (!tn.length || el.closest('[aria-hidden="true"], .br-page, .kbd-mock, .vh, .am-v11')) continue;
            n.texts++;
            const label = `"${el.textContent.trim().slice(0, 28)}"`;
            const cs = getComputedStyle(el);
            if (cs.display !== 'inline' && !/auto|scroll/.test(o.x + o.y)) {
              if (o.x !== 'visible' && el.scrollWidth - el.clientWidth > 1.5) {
                faults.push(`${fid}: V2 text cut sideways ${label} (${el.scrollWidth} > ${el.clientWidth})`);
              }
              if (o.y !== 'visible' && el.scrollHeight - el.clientHeight > 5) {
                faults.push(`${fid}: V2 text cut vertically ${label} (${el.scrollHeight} > ${el.clientHeight})`);
              }
            }
            for (const t of tn) {
              const rng = document.createRange();
              rng.selectNodeContents(t);
              const tr = rng.getBoundingClientRect();
              if (tr.width < 0.5) continue;
              const tc = clip(tr, t.parentElement === el ? { parentElement: el } : el, vp);
              if (!tc.clipper || tc.scroller) continue;
              const lostX = tr.width - tc.w;
              const lostY = tr.height - tc.h;
              if (lostX <= 2 && lostY <= 5) continue;
              if ((tc.w < 0.5 || tc.h < 0.5) && el.closest('.am3-n .r2, .am3-n .cx, .am3-n .hs')) continue;
              faults.push(`${fid}: V2 text clipped by <${tc.clipper.tagName.toLowerCase()} class="${tc.clipper.className}"> ${label} (lost ${lostX.toFixed(1)} × ${lostY.toFixed(1)})`);
            }
          }
          // V3 + V4
          const ctl = [...vp.querySelectorAll('button, a[href], input, summary, [role="switch"], [role="button"][tabindex]')]
            .filter(shown)
            .map(el => {
              const box = el.getBoundingClientRect();
              const style = getComputedStyle(el);
              const clearHit = compact && touch && el.matches('.inp, .rng input, .t-date-input')
                && style.borderTopColor === 'rgba(0, 0, 0, 0)';
              const r = clearHit ? {
                left: box.left, right: box.right,
                top: box.top + parseFloat(style.borderTopWidth),
                bottom: box.bottom - parseFloat(style.borderBottomWidth),
              } : box;
              const c = clip(r, el, vp);
              return { el, r, c, layer: el.closest(OVERLAY) };
            })
            .filter(x => x.c.w > 1 && x.c.h > 1);
          n.controls += ctl.length;
          for (let i = 0; i < ctl.length; i++) {
            for (let j = i + 1; j < ctl.length; j++) {
              const a = ctl[i], b = ctl[j];
              if (a.layer !== b.layer || a.el.contains(b.el) || b.el.contains(a.el)) continue;
              if (a.el.closest('label') && a.el.closest('label') === b.el.closest('label')) continue;
              if (a.el.closest('.rng2') && a.el.closest('.rng2') === b.el.closest('.rng2')
                  && a.el.matches('input[type="range"]') && b.el.matches('input[type="range"]')) continue;
              const w = Math.min(a.c.x2, b.c.x2) - Math.max(a.c.x1, b.c.x1);
              const h = Math.min(a.c.y2, b.c.y2) - Math.max(a.c.y1, b.c.y1);
              if (w > 1.5 && h > 1.5) {
                faults.push(`${fid}: V3 controls overlap by ${w.toFixed(0)} × ${h.toFixed(0)}: "${(a.el.innerText || a.el.getAttribute('aria-label') || a.el.tagName).trim().slice(0, 24)}" and "${(b.el.innerText || b.el.getAttribute('aria-label') || b.el.tagName).trim().slice(0, 24)}"`);
              }
            }
          }
          if (touch) {
            for (const { el } of ctl) {
              if (el.matches('button')) continue;
              if (el.closest('.br-drawer, .data-row, .kbd-mock') || el.matches('input[type="checkbox"], input[type="radio"]')) continue;
              if (el.matches('a') && getComputedStyle(el).display === 'inline') continue;
              let hh = touchHeight(el);
              const lab = el.closest('label');
              if (lab) hh = Math.max(hh, touchHeight(lab));
              n.touchTargets++;
              if (!compact && hh < 43.5) {
                faults.push(`${fid}: V4 touch target ${hh.toFixed(1)}px < 44px on <${el.tagName.toLowerCase()} class="${el.className}"> "${(el.innerText || el.getAttribute('aria-label') || '').trim().slice(0, 24)}"`);
              }
            }
          }
          // D49: one state, shown once
          const before = frame.hasAttribute('data-d49-before');
          let beforeHit = false;
          for (const bar of vp.querySelectorAll('.utb')) {
            const sub = bar.nextElementSibling && bar.nextElementSibling.matches('.sub-bar') ? bar.nextElementSibling : null;
            const ws = words(bar.innerText + ' ' + (sub ? sub.innerText : ''));
            const dup = [...new Set(ws.filter((w, i) => ws.indexOf(w) !== i))];
            n.d49Bars++;
            if (dup.length) {
              if (before) beforeHit = true;
              else faults.push(`${fid}: D49 the top bar says "${dup.join('", "')}" twice`);
            }
            if (bar.parentElement.matches('.page') && bar.parentElement.parentElement === vp) {
              const H = VPH[W] || 900;
              const set = new Set(ws);
              n.d49Bodies++;
              for (const st of vp.querySelectorAll('[role="status"], [role="alert"], [role="alertdialog"], [aria-live], .alert, .am3-sum, .ph-screen, [data-page-state]')) {
                if (st.closest('.utb, .sub-bar') || !shown(st)) continue;
                if (st.getBoundingClientRect().top - vr.top >= H) continue;
                const again = [...new Set(words(st.innerText))].filter(w => set.has(w));
                if (again.length) {
                  if (before) beforeHit = true;
                  else faults.push(`${fid}: D49 "${again.join('", "')}" is in the top bar and again in the body (${st.className || st.getAttribute('role')})`);
                }
              }
            }
          }
          if (before) {
            if (beforeHit) n.d49BeforeCaught++;
            else faults.push(`${fid}: D49 rule did not catch the "before" bar`);
          }
          // Agent Map stage, nodes, and C28 map -> session log -> legend order
          for (const am of vp.querySelectorAll('.am3[data-am3]')) {
            n.maps++;
            const stage = am.querySelector('.am3-stage');
            const canvas = am.querySelector('.am3-canvas');
            if (!stage || !canvas) {
              faults.push(`${fid}: AM missing stage or canvas`);
              continue;
            }
            const cr = canvas.getBoundingClientRect();
            if (canvas.offsetWidth > stage.clientWidth + 1) {
              faults.push(`${fid}: AM canvas ${canvas.offsetWidth}px wider than its stage ${stage.clientWidth}px`);
            }
            const nodes = [...am.querySelectorAll('.am3-n')].map(el => ({ el, id: el.dataset.id, r: el.getBoundingClientRect() }));
            n.mapNodes += nodes.length;
            if (!nodes.some(x => x.el.classList.contains('hub'))) {
              faults.push(`${fid}: AM no Director hub`);
            }
            for (const a of nodes) {
              if (a.r.left < cr.left - 1 || a.r.right > cr.right + 1 || a.r.top < cr.top - 1 || a.r.bottom > cr.bottom + 1) {
                faults.push(`${fid}: AM node ${a.id} outside the canvas`);
              }
              if (!compact && touch && a.r.height < 43.5) {
                faults.push(`${fid}: AM node ${a.id} is ${a.r.height.toFixed(0)}px tall on a touch width`);
              }
              if (!a.el.classList.contains('is-more') && !/\bs-(working|review|finished|failed|you|idle|queued|unknown)\b/.test(a.el.className)) {
                faults.push(`${fid}: AM node ${a.id} has no valid state class`);
              }
            }
            n.mapEdges += am.querySelectorAll('.am3-edges path').length;
            const legend = vp.querySelector('.am-legend');
            const log = vp.querySelector('.am-session-log');
            if (!legend) faults.push(`${fid}: AM legend missing`);
            if (!log) faults.push(`${fid}: AM session log missing`);
            if (vp.querySelector('.am-main.is-rail') || am.dataset.rail) {
              faults.push(`${fid}: C28 the side rail is back`);
            }
            if (legend && log) {
              const lr = legend.getBoundingClientRect();
              const ar = am.getBoundingClientRect();
              const gr = log.getBoundingClientRect();
              const sheet = vp.querySelector('[data-am-sheet] .drw');
              const above = sheet ? sheet.getBoundingClientRect() : ar;
              if (gr.top < ar.bottom - 1) faults.push(`${fid}: C28 the session log is not below the map`);
              if (gr.top - above.bottom > 28 || gr.top < above.bottom - 1) {
                faults.push(`${fid}: C28 the session log's top is ${(gr.top - above.bottom).toFixed(1)} px from the ${sheet ? "sheet's" : "map's"} bottom edge`);
              }
              if (lr.top < gr.bottom - 1 || lr.top - gr.bottom > 28) {
                faults.push(`${fid}: C28 the legend does not follow the session log (${(lr.top - gr.bottom).toFixed(1)} px)`);
              }
            }
          }
        }
        return { faults, n };
      }, { VPH: Object.fromEntries(VIEWPORTS_V3), compact });
      faults.push(...v3Res.faults.slice(0, 60));
      summary.v3 = v3Res.n;

      // 2. C23 served font (font bytes SHA-256, ce-font.css declaration, --mono stack, and CDP drawn faces)
      {
        const font = { drawn: {} };
        if (!fontBytes) {
          faults.push(`C23 ${FONT_FILE} could not be read from ${deckMode ? 'deck shared/' : 'served ce-font.css'}`);
        } else {
          const gotFontSha = sha256(fontBytes);
          font.sha256 = gotFontSha;
          if (gotFontSha !== FONT_SHA) {
            faults.push(`C23 ${FONT_FILE} is ${gotFontSha.slice(0, 12)}…, not the served file`);
          }
          if (deckMode) {
            const inDeck = htmlText.match(/<style data-font>[\s\S]*?url\(data:font\/woff2;base64,([A-Za-z0-9+\/=]+)\)[\s\S]*?<\/style>/);
            if (!inDeck) {
              faults.push('C23 the deck holds no face block');
            } else {
              font.deck = sha256(Buffer.from(inDeck[1], 'base64'));
              if (font.deck !== gotFontSha) faults.push('C23 the face inside the deck is not the shared copy');
              if (/unicode-range/.test(inDeck[0])) faults.push("C23 the deck's face has a unicode-range");
            }
          }
        }
        if (!fontCssText) {
          faults.push('C23 font stylesheet text is missing');
        } else {
          const expectedUrl = deckMode ? `url("${FONT_FILE}")` : `url("fonts/${FONT_FILE}")`;
          if (!/font-family:\s*"CE Source Code Pro"/.test(fontCssText) || !fontCssText.includes(expectedUrl) || /unicode-range/.test(fontCssText)) {
            faults.push(`C23 font stylesheet does not declare "CE Source Code Pro" from ${expectedUrl} without a unicode-range`);
          }
        }
        const mono = cssText.match(/--mono:\s*([^;]+);/);
        if (!mono || !/^"CE Source Code Pro"/.test(mono[1].trim())) {
          faults.push(`C23 --mono does not start with "CE Source Code Pro" (${mono && mono[1].slice(0, 60)})`);
        }
        const c23Samples = deckMode
          ? [
            ['button', '[data-frame="K.1440"] .btn'],
            ['tab', '[data-frame="2.1"] .sub-tab'],
            ['list row', '[data-frame="2.1"] .data-row .wt-branch'],
            ['map node', '[data-frame="9.C-1440-new"] .am3-n .ct'],
            ['field', '[data-frame="K.1440"] input.inp'],
            ['top bar', '[data-frame="2.1"] .utb-link'],
            ['log row', '[data-frame="9.C-411-new"] .am-log-row .lm'],
          ]
          : scope === 'template'
            ? [
              ['button', '[data-frame="K.1440"] .t-date-cal:not([hidden]) .t-date-day'],
              ['field', '[data-frame="K.1440"] .t-date-input'],
              ['top bar', '[data-frame="K.1440"] .utb-link'],
            ]
            : [
              ['button', '[data-frame="K.1440"] .dash .btn:not(.ibtn)'],
              ['tab', '[data-frame="K.1440"] .sub-tab'],
              ['map node', '.am3-n .ct'],
              ['field', '[data-frame="K.1440"] input.inp'],
              ['top bar', '[data-frame="K.1440"] .utb-link'],
              ['log row', '.am-log-row .lm'],
            ];
        const cdpF = await page.context().newCDPSession(page);
        await cdpF.send('DOM.enable');
        await cdpF.send('CSS.enable');
        const { root: rootF } = await cdpF.send('DOM.getDocument', { depth: 0 });
        for (const [what, sel] of c23Samples) {
          const { nodeId } = await cdpF.send('DOM.querySelector', { nodeId: rootF.nodeId, selector: sel });
          if (!nodeId) {
            faults.push(`C23 no ${what} to read the face from`);
            continue;
          }
          const { fonts } = await cdpF.send('CSS.getPlatformFontsForNode', { nodeId });
          const fam = fonts.map(f => `${f.familyName}${f.isCustomFont ? '' : ' (device)'}`);
          font.drawn[what] = fam.join(', ') || 'no text';
          if (!fonts.length) {
            faults.push(`C23 the ${what} sample holds no text to read the face from`);
          }
          if (fonts.some(f => !f.isCustomFont || !/Source ?Code/i.test(f.familyName))) {
            faults.push(`C23 the ${what} is drawn in ${fam.join(', ')}, not only the served face`);
          }
        }
        await cdpF.detach();
        summary.v31.c23Font = font;
      }

      // 3. v3.1 / v3.1.1 checks (full kit scope: C8, C19, C20, C29, C30 DOM presence, C13/C28)
      if (scope === 'kit') {
        for (const reqSb of [
          '--sb-track: #000000',
          '--sb-thumb: #c81a1a',
          '--sb-thumb-hover: #9e231f',
          'scrollbar-width: thin',
          '@supports not selector(::-webkit-scrollbar)',
        ]) {
          if (!cssText.includes(reqSb)) faults.push(`C8 missing scrollbar rule "${reqSb}" in ce-ui.css`);
        }
        const v31 = await page.evaluate(isDeckMode => {
          const faults = [];
          const hex = rgb => {
            const m = String(rgb || '').match(/[\d.]+/g);
            if (!m) return '';
            const vals = /^color\(/.test(rgb) ? m.slice(0, 3).map(v => Math.round(Number(v) * 255)) : m.slice(0, 3).map(Number);
            return '#' + vals.map(v => Math.max(0, Math.min(255, Math.round(v))).toString(16).padStart(2, '0')).join('');
          };
          const rendered = el => {
            const r = el.getBoundingClientRect();
            const cs = getComputedStyle(el);
            return r.width > 0 && r.height > 0 && cs.display !== 'none' && cs.visibility !== 'hidden';
          };
          const rootStyle = getComputedStyle(document.documentElement);
          const c8Thumb = rootStyle.getPropertyValue('--sb-thumb').trim().toLowerCase();
          if (c8Thumb !== '#c81a1a') faults.push(`C8 thumb colour is ${c8Thumb}, expected #c81a1a`);

          // C19 · D69 · "in review" is true white (#f9faf9) with the i glyph and its word; never renders in --info blue
          const INFO = '#82b4ff';
          const REV = '#f9faf9';
          let marks = 0;
          let words = 0;
          let fills = 0;
          let timelineFills = 0;
          let barFills = 0;
          const revTok = rootStyle.getPropertyValue('--review').trim().toLowerCase();
          if (revTok !== REV) faults.push(`C19 --review is "${revTok}", not ${REV}`);
          const fidOf = el => el.closest('[data-frame]')?.dataset.frame || 'deck';
          for (const el of document.querySelectorAll('.t-review, .st.p-review, .st.p-review > span, .badge.p-review, .badge.p-review .sg, .am3-n.s-review .sm, .am3-n.s-review .stw, .am3-n .r, .am3-rl .r')) {
            if (!el.closest('.vp')) continue;
            const c = hex(getComputedStyle(el).color);
            marks++;
            if (c !== REV) faults.push(`C19 ${fidOf(el)}: review mark <${el.className}> is ${c}, not ${REV}`);
          }
          for (const el of document.querySelectorAll('.badge.p-review')) {
            if (!el.closest('.vp')) continue;
            const b = hex(getComputedStyle(el).borderTopColor);
            if (b !== REV) faults.push(`C19 ${fidOf(el)}: review badge border is ${b}`);
          }
          const nodes = document.querySelectorAll('.vp .am3-n.s-review').length;
          for (const el of document.querySelectorAll('.vp .fb-review, .vp .tl-seg.k-review, .vp .sbar-seg.k-review')) {
            const bg = getComputedStyle(el).backgroundColor;
            const m = bg.match(/[\d.]+/g).map(Number).slice(0, 3).map(v => (/^color\(/.test(bg) ? Math.round(v * 255) : v));
            fills++;
            if (rendered(el)) {
              if (el.matches('.tl-seg.k-review')) timelineFills++;
              if (el.matches('.sbar-seg.k-review, .fb-review')) barFills++;
            }
            if (Math.max(m[0], m[1], m[2]) - Math.min(m[0], m[1], m[2]) > 14 || m[0] < 120 || m[0] > 235) {
              faults.push(`C19 ${fidOf(el)}: review fill <${el.className}> is rgb(${m.slice(0, 3).join(', ')}), not the review white at reduced strength`);
            }
          }
          const tw = document.createTreeWalker(document.getElementById('app'), NodeFilter.SHOW_TEXT);
          for (let n = tw.nextNode(); n; n = tw.nextNode()) {
            if (!/^(\d+\s+)?in review$/.test(n.textContent.trim())) continue;
            const el = n.parentElement;
            if (!el.closest('.vp') || !el.getClientRects().length) continue;
            words++;
            if (hex(getComputedStyle(el).color) === INFO) {
              faults.push(`C19 ${fidOf(el)}: the words "in review" are drawn in --info`);
            }
            const g = el.previousElementSibling?.matches?.('.sg, i')
              ? el.previousElementSibling
              : el.querySelector(':scope > i, :scope > .sg') || el.parentElement.querySelector(':scope > .sg, :scope > i');
            if (g && g.matches('.sg')) {
              if (hex(getComputedStyle(g).color) === INFO) {
                faults.push(`C19 ${fidOf(el)}: the glyph beside "in review" is drawn in --info`);
              }
              if (!g.classList.contains('g-review')) {
                faults.push(`C19 ${fidOf(el)}: "in review" carries the glyph ${g.className}, not g-review`);
              }
            }
          }
          for (const g of document.querySelectorAll('.vp .am3-n .sm > .sg, .vp .am3-n .stw > .sg')) {
            if (g.classList.contains('g-review') && hex(getComputedStyle(g).color) === INFO) {
              faults.push(`C19 ${fidOf(g)}: a map node shows a blue i`);
            }
          }
          const w = document.querySelector('.vp .st.p-working');
          if (w && hex(getComputedStyle(w).color) !== INFO) {
            faults.push('C19 working is no longer --info');
          }
          const c19 = {
            reviewMarks: marks,
            inReviewWords: words,
            reviewFills: fills,
            reviewTimelineFills: timelineFills,
            reviewBarFills: barFills,
            reviewMapNodes: nodes,
          };
          if (isDeckMode
            ? (marks < 20 || words < 10 || fills < 8 || timelineFills < 1 || barFills < 1 || nodes < 4)
            : (marks < 2 || words < 1 || fills < 2 || timelineFills < 1 || barFills < 1 || nodes < 1)) {
            faults.push(`C19 the rule found too little to check (${JSON.stringify(c19)})`);
          }

          // C20 · D69 · kit hardening (K1 .vp base type & K2 computed type/colour in 7 host contexts)
          const kit = document.querySelector('[data-frame="K.1440"] .vp');
          const app = document.getElementById('app');
          let c20Checked = 0;
          const c20Missing = [];
          if (!kit) {
            faults.push('C20 no K.1440 frame');
          } else {
            const COMPONENTS = [
              ['.btn:not(.pri)', ['.btn']],
              ['.btn.pri', ['.btn']],
              ['.brand-btn', ['.brand-btn']],
              ['.chip', ['.chip']],
              ['.seg', ['button']],
              ['.inp', ['.inp']],
              ['[data-t-select]', ['.t-sel-btn', '.t-sel-list', '.t-sel-opt', '.t-sel-opt small']],
              ['.t-date', ['.t-date-input', '.t-date-cal', '.t-date-day', '.t-date-nav']],
              ['.sw', ['.sw']],
              ['.cbx', ['.cbx']],
              ['.badge', ['.badge']],
              ['.menu', ['.menu-item']],
              ['.st.p-review', ['.st', '.sg']],
              ['.st.p-working', ['.st', '.sg']],
            ];
            const HOSTS = {
              plain: '<div data-host></div>',
              field: '<label class="fld"><span>Label</span><span data-host></span></label>',
              tableCell: '<table class="tbl"><tbody><tr><td data-host></td></tr></tbody></table>',
              chartCell: '<table class="chart-tbl"><tbody><tr><td data-host></td></tr></tbody></table>',
              disclosure: '<details class="disc" open><summary><span>Summary</span></summary><div data-host></div></details>',
              summary: '<details class="disc" open><summary data-host></summary></details>',
              foreign: '<div style="font: italic 700 19px/31px serif; color: rgb(1, 2, 3); letter-spacing: 3px" data-host></div>',
            };
            const PROPS = ['font-size', 'line-height', 'color', 'font-family', 'font-weight', 'font-style', 'letter-spacing'];
            const box = document.createElement('div');
            box.style.cssText = 'position:absolute;left:-99999px;top:0;width:1440px';
            box.innerHTML = `<div class="vp" data-w="1440" style="width:1440px">${Object.entries(HOSTS).map(([k, h]) => `<div data-case="${k}">${h}</div>`).join('')}</div>`;
            const outer = document.createElement('div');
            outer.style.cssText = 'font: italic 700 19px/31px serif; color: rgb(1, 2, 3)';
            outer.append(box);
            document.body.append(outer);
            const vp = box.querySelector('.vp');
            const cs = getComputedStyle(vp);
            const textTok = rootStyle.getPropertyValue('--text').trim().toLowerCase();
            if (cs.fontSize !== '13px' || cs.lineHeight !== '18px' || hex(cs.color) !== textTok
                || cs.fontStyle !== 'normal' || cs.fontWeight !== '400'
                || (/serif/.test(cs.fontFamily) && !/mono/.test(cs.fontFamily))) {
              faults.push(`C20 K1 .vp inside a foreign page computes ${cs.fontStyle} ${cs.fontWeight} ${cs.fontSize}/${cs.lineHeight} ${hex(cs.color)}, not normal 400 13px/18px ${textTok}`);
            }
            for (const [rootSel, parts] of COMPONENTS) {
              const src = kit.querySelector(rootSel) || app.querySelector('.vp ' + rootSel);
              if (!src) { c20Missing.push(rootSel); continue; }
              const val = {};
              for (const k of Object.keys(HOSTS)) {
                const c = src.cloneNode(true);
                c.querySelectorAll('[hidden]').forEach(e => e.removeAttribute('hidden'));
                box.querySelector(`[data-case="${k}"] [data-host]`).replaceChildren(c);
                val[k] = parts.map(p => {
                  const el = c.matches(p) ? c : c.querySelector(p);
                  if (!el) return null;
                  const s = getComputedStyle(el);
                  return Object.fromEntries(PROPS.map(x => [x, s.getPropertyValue(x)]));
                });
              }
              parts.forEach((p, i) => {
                if (!val.plain[i]) { c20Missing.push(rootSel + ' ' + p); return; }
                c20Checked++;
                for (const k of Object.keys(HOSTS)) {
                  if (k === 'plain') continue;
                  for (const x of PROPS) {
                    if ((p === '.st' || p === '.sg') && x !== 'color') continue;
                    if (val[k][i][x] !== val.plain[i][x]) {
                      faults.push(`C20 ${rootSel} ${p}: ${x} is ${val[k][i][x]} inside ${k}, ${val.plain[i][x]} on its own`);
                    }
                  }
                }
              });
            }
            outer.remove();
            if (c20Checked < 20 || c20Missing.length) {
              faults.push(`C20 the rule did not find every component (${c20Checked} parts, missing ${c20Missing.join(', ') || 'none'})`);
            }
          }

          // C29: empty-state icon 20x20 & v3.2 icons in sprite
          const h = document.createElement('div');
          h.className = 'vp';
          h.innerHTML = '<div class="empty"><svg class="ic" viewBox="0 0 16 16"><use href="#ic-contact"/></svg></div>';
          h.style.cssText = 'position:absolute;left:-999px';
          document.body.append(h);
          const er = h.querySelector('.ic').getBoundingClientRect();
          h.remove();
          if (Math.abs(er.width - 20) > 0.1 || Math.abs(er.height - 20) > 0.1) {
            faults.push(`C29 empty-state icon is ${er.width}x${er.height}, not 20x20`);
          }
          for (const id of ['ic-contact', 'ic-card', 'ic-attach', 'ic-image', 'ic-voice', 'ic-inbox', 'ic-zoom']) {
            if (!document.querySelector(`symbol#${id}`)) faults.push(`C29/v3.2 missing sprite symbol #${id}`);
          }
          // C26 (v3.2.3): unknown shape present, parked behind shape removed from sprite
          for (const need of ['ok', 'danger', 'warn', 'review', 'info', 'working', 'neutral', 'queued', 'loading', 'absent', 'unknown']) {
            if (!document.querySelector(`symbol#sg-${need}`)) faults.push(`C26 missing sprite symbol #sg-${need}`);
          }
          if (document.querySelector('symbol#sg-behind')) faults.push('C26 the parked CLI mark (sg-behind) is still in the sprite');

          // C30 (v3.2.3): static DOM presence of queue/holds toggles & absence-only seat health mark
          const qhTogglesChecked = document.querySelectorAll('#app .vp [data-qh-toggle]').length;
          const healthMarksChecked = document.querySelectorAll('#app .vp .sg.g-absent').length;
          const parkedBehind = document.querySelectorAll('#app .g-behind, #app .sg-behind, #app [data-health="cli"], #app [data-sg="behind"]').length;
          if (qhTogglesChecked < 1) faults.push('C30 no queue/holds toggle found');
          if (healthMarksChecked < 1) faults.push('C30 no absence seat health mark found');
          if (parkedBehind > 0) faults.push(`C30 the parked CLI mark is drawn (${parkedBehind})`);
          if (/CLI older/.test(document.getElementById('app').textContent)) faults.push('C30 a frame still says CLI older');
          for (const hb of document.querySelectorAll('#app .vp .hb')) {
            if (hb.dataset.health !== 'absent' || !hb.querySelector('.sg.g-absent')) {
              faults.push(`C30 a health mark is not the absence mark (${hb.dataset.health})`);
            }
          }

          return {
            faults,
            c8Thumb,
            c19,
            c20: { componentPartsChecked: c20Checked, hosts: 7, missing: c20Missing },
            c30: { qhTogglesChecked, healthMarksChecked },
          };
        }, deckMode);
        faults.push(...v31.faults);
        Object.assign(summary.v31, { c8Thumb: v31.c8Thumb, c19: v31.c19, c20: v31.c20, c30: v31.c30 });

        // C13/C28 45-fleet fit via __ceMeasureMap if present
        const hasMeasureMap = await page.evaluate(() => typeof window.__ceMeasureMap === 'function');
        if (hasMeasureMap) {
          const fit = {};
          const fitChecks = { cases: 0, widthChecked: 0, attnChecked: 0, zonesChecked: 0, textChecked: 0, touchChecked: 0, minTextPx: 999, minTouchNodeH: 999 };
          for (const ref of AGENT_MAP_CASES) {
            const m = await page.evaluate(([w, h, n]) => window.__ceMeasureMap(w, h, n), [ref.screen[0], ref.screen[1], ref.agents]);
            const key = `${ref.screen[0]}x${ref.screen[1]}@${ref.agents}`;
            fit[key] = m;
            fitChecks.cases++;
            if (m.mapW > 0 && m.mapW <= m.stageW + 1) fitChecks.widthChecked++;
            else faults.push(`C13 ${key}: mapW ${m.mapW} > stageW ${m.stageW}`);
            if (m.attnShown) fitChecks.attnChecked++;
            else faults.push(`C13 ${key}: attention nodes hidden`);
            if (m.zonesShown) fitChecks.zonesChecked++;
            else faults.push(`C13 ${key}: zone hidden`);
            if (m.minText >= 11.99 && m.smallText === '') fitChecks.textChecked++;
            else faults.push(`C13 ${key}: small text ${m.minText} (${m.smallText})`);
            fitChecks.minTextPx = Math.min(fitChecks.minTextPx, m.minText);
            if (m.touch) {
              fitChecks.touchChecked++;
              fitChecks.minTouchNodeH = Math.min(fitChecks.minTouchNodeH, m.minNodeH);
              if (!compact && m.minNodeH < 43.5) faults.push(`C13 ${key}: touch minNodeH ${m.minNodeH} < 43.5`);
            }
          }
          summary.v31.c13Fit = fit;
          summary.v31.c13FitChecks = fitChecks;
        }
      }

      // 4. v3.2.1 / v3.2.3 rules (D83 removals, banned sinks, touch links & tap area <= 2x control, R1, I11, rule 11)
      const f321 = [];
      // 4a. Removed names stay removed (HTML, CSS, helpers, engine + live exports)
      for (const [what, re] of [
        ['the attribute data-hit-44', /data-hit-44/],
        ['the class .row-btn', /\brow-btn\b/],
        ['a block of legacy names', /legacy names kept/i],
        ['the parked CLI glyph g-behind', /\bg-behind\b/],
        ['the parked CLI sprite sg-behind', /\bsg-behind\b/],
      ]) {
        if (re.test(htmlText)) f321.push(`removed code is back in page HTML: ${what}`);
        if (re.test(cssText)) f321.push(`removed code is back in ce-ui.css: ${what}`);
        if (re.test(helpersText)) f321.push(`removed code is back in ce-ui.js: ${what}`);
        if (re.test(agentMapText)) f321.push(`removed code is back in ce-agent-map.js: ${what}`);
      }
      if (/\.hist(?:-row)?\b/.test(cssText)) {
        f321.push('removed code is back in ce-ui.css: preview history .hist rules');
      }
      const sinkWords = { helpers: 0, engine: 0 };
      for (const word of BANNED_SINK_WORDS) {
        if (helpersText.includes(word)) { sinkWords.helpers++; f321.push(`v3.2.3 ce-ui.js holds banned sink word "${word}"`); }
        if (agentMapText.includes(word)) { sinkWords.engine++; f321.push(`v3.2.3 ce-agent-map.js holds banned sink word "${word}"`); }
      }
      summary.v323.sinkWords = sinkWords;
      if (!deckMode) {
        const liveExports = await page.evaluate(() => ({
          ceui: window.CEUI ? Object.keys(window.CEUI) : null,
          ceam: window.CEAM ? Object.keys(window.CEAM) : null,
          amHealthKeys: window.CEAM && window.CEAM.AM_HEALTH ? Object.keys(window.CEAM.AM_HEALTH) : null,
        }));
        if (!liveExports.ceui) {
          f321.push('window.CEUI is not loaded');
        } else {
          for (const n of ['hit', 'pill']) {
            if (liveExports.ceui.includes(n)) f321.push(`the helpers export ${n} again`);
          }
          for (const n of ['raw', 'esc', 'url', 'useSink', 'setMarkup']) {
            if (!liveExports.ceui.includes(n)) f321.push(`the helpers do not export ${n}`);
          }
        }
        if (liveExports.ceam) {
          if (liveExports.ceam.includes('AM_SG')) f321.push('the engine exports AM_SG again');
          for (const n of ['amGlyph', 'amRcls', 'amWord', 'amTimeWord']) {
            if (!liveExports.ceam.includes(n)) f321.push(`the engine does not export ${n}`);
          }
          if (liveExports.amHealthKeys && liveExports.amHealthKeys.includes('cli')) {
            f321.push('the engine AM_HEALTH still exports parked cli');
          }
        }
        summary.v321.exports = {
          helpers: liveExports.ceui ? liveExports.ceui.length : 0,
          engine: liveExports.ceam ? liveExports.ceam.length : 0,
        };
      } else {
        const parseExp = t => (t.match(/window\.CE(?:UI|AM) = \{ ([^}]*?)(?:, get AM_CH|\s*\})/) || [, ''])[1].split(', ').filter(Boolean);
        const ceui = parseExp(helpersText);
        const ceam = parseExp(agentMapText);
        for (const n of ['hit', 'pill']) if (ceui.includes(n)) f321.push(`the helpers export ${n} again`);
        for (const n of ['AM_SG']) if (ceam.includes(n)) f321.push(`the engine exports ${n} again`);
        for (const n of ['raw', 'esc', 'url', 'useSink', 'setMarkup']) if (!ceui.includes(n)) f321.push(`the helpers do not export ${n}`);
        for (const n of ['amGlyph', 'amRcls', 'amWord', 'amTimeWord']) if (!ceam.includes(n)) f321.push(`the engine does not export ${n}`);
        summary.v321.exports = { helpers: ceui.length, engine: ceam.length + 1 };
      }
      // 4a2. v3.2.3 Rule 11 (#797): unknown seat state ("state not reported" / "state not recognised", "last read", ? mark, never idle)
      if (scope === 'kit') {
        const rule11 = await page.evaluate(() => {
          const out = { nodes: 0, frames: new Set(), drawers: 0, legend: false, words: null, faults: [] };
          const SAY = /state not (reported|recognised)/;
          for (const n of document.querySelectorAll('#app .am3-n.s-unknown')) {
            const fid = n.closest('[data-frame]')?.dataset.frame || '?';
            const tip = n.dataset.tip || '';
            out.nodes++;
            out.frames.add(fid);
            if (!n.querySelector('.sg.g-unknown')) out.faults.push(`${fid}/${n.dataset.id}: 11 the unknown node has no ? mark`);
            if (n.querySelector('.sg.g-neutral')) out.faults.push(`${fid}/${n.dataset.id}: 11 the unknown node carries the idle mark`);
            if (/\bidle\b/.test(n.textContent + ' ' + tip)) out.faults.push(`${fid}/${n.dataset.id}: 11 the unknown node says idle`);
            if (!SAY.test(tip) || !/last read/.test(tip)) out.faults.push(`${fid}/${n.dataset.id}: 11 the tooltip does not say the state is not reported and when it was last read`);
            if (!n.classList.contains('t-chip') && !SAY.test(n.querySelector('.stw')?.textContent || '')) out.faults.push(`${fid}/${n.dataset.id}: 11 the node's state word is not "state not reported"`);
          }
          for (const d of document.querySelectorAll('#app [data-am-drawer]')) {
            const chip = d.querySelector('.drw-hd .sub .st');
            if (!chip || !chip.querySelector('.g-unknown')) continue;
            out.drawers++;
            const fid = d.closest('[data-frame]')?.dataset.frame || '?';
            const sub = d.querySelector('.drw-hd .sub').textContent;
            if (!SAY.test(sub) || !/last read/.test(sub) || /\bidle\b/.test(sub) || chip.querySelector('.g-neutral')) {
              out.faults.push(`${fid}: 11 the drawer of an unknown seat does not say "state not reported … last read" with the ? mark only`);
            }
          }
          out.legend = Boolean(document.querySelector('#app .am-legend .sg.g-unknown'));
          if (!out.legend) out.faults.push('11 the legend does not list the unknown state');
          if (out.nodes < 1) out.faults.push('11 no unknown seat node (.am3-n.s-unknown) was rendered');
          const A = window.CEAM;
          out.words = A && A.amWord
            ? [A.amWord({ st: 'unknown' }), A.amWord({ st: 'unknown', words: 'state not recognised' }), A.amTimeWord({ st: 'unknown' }), A.amWord({ st: 'idle' })]
            : null;
          return { ...out, frames: out.frames.size };
        });
        if (!rule11.words && deckMode && helpersText && agentMapText) {
          const wCtx = await createGuardedContext(browser, null);
          try {
            const wp = await wCtx.newPage();
            await wp.setContent('<!DOCTYPE html><html><head><meta charset="utf-8"></head><body></body></html>');
            await wp.addScriptTag({ content: helpersText });
            await wp.addScriptTag({ content: `window.CEUI.useSink(${SITE_SINK_EXPR});` });
            await wp.addScriptTag({ content: agentMapText });
            rule11.words = await wp.evaluate(() => {
              const A = window.CEAM;
              return A && A.amWord
                ? [A.amWord({ st: 'unknown' }), A.amWord({ st: 'unknown', words: 'state not recognised' }), A.amTimeWord({ st: 'unknown' }), A.amWord({ st: 'idle' })]
                : null;
            });
          } finally {
            await wCtx.close();
          }
        }
        if (!rule11.words || rule11.words[0] !== 'state not reported' || rule11.words[1] !== 'state not recognised' || rule11.words[2] !== 'last read' || rule11.words[3] !== 'idle') {
          rule11.faults.push(`11 the engine's words are ${JSON.stringify(rule11.words)}`);
        }
        f321.push(...rule11.faults);
        summary.v323.unknown = {
          nodes: rule11.nodes,
          frames: rule11.frames,
          drawers: rule11.drawers,
          legend: rule11.legend,
          words: rule11.words,
        };
      }

      // 4a3. v3.2.3 C7: open calendar day buttons sit on top of what the popover covers
      //      (pairs with the V3 OVERLAY exemption for .t-date-cal).
      {
        const c7 = await page.evaluate(async isKitScope => {
          const out = { calendars: 0, days: 0, hit: 0, frames: [], faults: [] };
          const savedX = scrollX;
          const savedY = scrollY;
          const shown = el => Boolean(el)
            && el.checkVisibility({ checkOpacity: false, checkVisibilityCSS: true })
            && !(el.closest('details:not([open])') && !el.closest('summary'));
          const frameVisibleRect = vp => {
            let { left: x1, top: y1, right: x2, bottom: y2 } = vp.getBoundingClientRect();
            for (let p = vp.parentElement; p && p !== document.documentElement; p = p.parentElement) {
              if (p === document.body) continue;
              const cs = getComputedStyle(p);
              if (cs.overflowX === 'visible' && cs.overflowY === 'visible') continue;
              const pr = p.getBoundingClientRect();
              if (cs.overflowX !== 'visible') {
                x1 = Math.max(x1, pr.left);
                x2 = Math.min(x2, pr.right);
              }
              if (cs.overflowY !== 'visible') {
                y1 = Math.max(y1, pr.top);
                y2 = Math.min(y2, pr.bottom);
              }
            }
            return { left: x1, top: y1, right: x2, bottom: y2, width: Math.max(0, x2 - x1), height: Math.max(0, y2 - y1) };
          };
          const inViewport = r => r.width > 0.5 && r.height > 0.5
            && r.right > 0 && r.left < innerWidth && r.bottom > 0 && r.top < innerHeight;
          try {
            for (const cal of document.querySelectorAll('#app [data-frame] .vp .t-date-cal:not([hidden])')) {
              const frame = cal.closest('[data-frame]');
              const vp = cal.closest('.vp');
              if (!frame || !vp) continue;
              if (
                frame.dataset.d32Before === 'true'
                || frame.hasAttribute('data-d49-before')
                || cal.closest('[data-kit-wrong], .vh, .visually-hidden')
              ) {
                continue;
              }
              if (!shown(vp) || !shown(cal)) continue;
              const cr0 = cal.getBoundingClientRect();
              if (cr0.width <= 0.5 || cr0.height <= 0.5) continue;

              cal.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
              await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));

              const vr = frameVisibleRect(vp);
              if (!inViewport(vr)) continue;

              const fid = frame.dataset.frame || '?';
              let days = 0;
              let hit = 0;
              for (const d of cal.querySelectorAll('.t-date-day')) {
                const r = d.getBoundingClientRect();
                const cx = r.left + r.width / 2;
                const cy = r.top + r.height / 2;
                if (!isKitScope && (cx < vr.left || cx > vr.right || cy < vr.top || cy > vr.bottom)) {
                  continue;
                }
                days++;
                if (r.width > 0.5 && r.height > 0.5 && shown(d)) {
                  const e = document.elementFromPoint(cx, cy);
                  if (e && d.contains(e)) hit++;
                }
              }
              if (!isKitScope && !days) continue;
              out.calendars++;
              out.days += days;
              out.hit += hit;
              if (!days || hit !== days) {
                out.faults.push(`${fid}: C7 ${days - hit} of ${days} calendar days are under something else`);
              }
              out.frames.push(`${fid}: ${hit}/${days} days on top`);
            }
          } finally {
            window.scrollTo({ left: savedX, top: savedY, behavior: 'instant' });
          }
          return out;
        }, scope === 'kit');
        f321.push(...c7.faults);
        if (scope === 'kit' && c7.calendars < 1) {
          f321.push('C7 no visible open calendar was measured');
        }
        summary.v323.c7 = {
          calendars: c7.calendars,
          days: c7.days,
          hit: c7.hit,
          popover: c7.frames,
        };
      }

      // 4b. Touch links keep 44 px tap area & no tap area > twice its control (above 88 px floor)
      const tapCheck = await page.evaluate(compact => {
        const bad = [];
        let links = 0;
        let wide = 0;
        for (const e of document.querySelectorAll('#app .vp[data-touch] :is(.crumbs a, [data-task-brief] .hd-r a)')) {
          const r = e.getBoundingClientRect();
          if (!r.width) continue;
          links++;
          const a = getComputedStyle(e, '::after');
          const ah = a.content !== 'none' && a.position === 'absolute' && a.pointerEvents !== 'none' ? parseFloat(a.height) || 0 : 0;
          if (!compact && Math.max(r.height, ah) < 43.5) {
            bad.push(`${e.closest('[data-frame]')?.dataset.frame || '?'}: touch link “${e.textContent.trim()}” has a ${Math.max(r.height, ah)} px tap area`);
          }
        }
        for (const e of document.querySelectorAll('#app .vp :is(a, button)')) {
          const r = e.getBoundingClientRect();
          if (!r.width) continue;
          const a = getComputedStyle(e, '::after');
          if (a.content === 'none' || a.position !== 'absolute') continue;
          const w = parseFloat(a.width);
          const h = parseFloat(a.height);
          if (h > Math.max(88, r.height * 2) || w > Math.max(88, r.width * 2)) {
            wide++;
            bad.push(`${e.closest('[data-frame]')?.dataset.frame || '?'}: the tap area of “${(e.textContent || e.getAttribute('aria-label') || '').trim().slice(0, 30)}” is ${w} × ${h} px`);
          }
        }
        return { bad, links, wide };
      }, compact);
      f321.push(...tapCheck.bad.slice(0, 20));
      if (scope === 'kit' && tapCheck.links < 2) {
        f321.push(`touch links check found only ${tapCheck.links} touch links (expected >= 2)`);
      }
      summary.v321.touchLinks = tapCheck.links;
      summary.v321.oversizedTapAreas = tapCheck.wide;

      // 4c. R1 (v3.2.1): controls side by side share one centre line; a button beside a field has the field's drawn height
      const r1 = await page.evaluate(() => {
        const faults = [];
        const out = { rows: 0, lines: 0, controls: 0, fieldButton: 0 };
        const CTRL = 'button, a.btn, .brand-btn, .wait-act, input:not([type="hidden"]):not([type="range"]):not([type="checkbox"]):not([type="radio"]):not(.t-date-native), select, textarea, .seg, .split, .t-sel-wrap, .t-date-box';
        const FIELD = 'input, select, textarea';
        const BTN = '.btn, .brand-btn, .wait-act';
        const vis = e => {
          const r = e.getBoundingClientRect();
          return r.width > 0 && r.height > 0 && getComputedStyle(e).visibility !== 'hidden';
        };
        const drawn = e => {
          const r = e.getBoundingClientRect();
          const c = getComputedStyle(e);
          const clear = w => /rgba\(\d+, \d+, \d+, 0\)|transparent/.test(w);
          const t = clear(c.borderTopColor) ? parseFloat(c.borderTopWidth) : 0;
          const b = clear(c.borderBottomColor) ? parseFloat(c.borderBottomWidth) : 0;
          return { top: r.top + t, bottom: r.bottom - b, h: r.height - t - b, c: (r.top + t + r.bottom - b) / 2 };
        };
        for (const vp of document.querySelectorAll('#app .vp')) {
          const fid = vp.closest('[data-frame]')?.dataset.frame || '?';
          for (const row of vp.querySelectorAll('*')) {
            const cs = getComputedStyle(row);
            if (!/flex/.test(cs.display) || /column/.test(cs.flexDirection)) continue;
            if (row.matches('.kit, .kit-row, .kit-cell, .kit-do, [data-kit-wrong]') || row.closest('[data-kit-wrong], .tmap')) continue;
            const kids = [...row.children].filter(k => k.matches(CTRL) && vis(k) && !['absolute', 'fixed'].includes(getComputedStyle(k).position));
            if (kids.length < 2) continue;
            out.rows++;
            const boxes = kids.map(k => ({ k, d: drawn(k) }));
            const used = new Set();
            for (const a of boxes) {
              if (used.has(a)) continue;
              const line = boxes.filter(b => !used.has(b) && Math.min(a.d.bottom, b.d.bottom) - Math.max(a.d.top, b.d.top) > 0.5 * Math.min(a.d.h, b.d.h));
              for (const b of line) used.add(b);
              if (line.length < 2) continue;
              out.lines++;
              out.controls += line.length;
              const cs2 = line.map(b => b.d.c);
              const spread = Math.max(...cs2) - Math.min(...cs2);
              if (spread > 0.5) {
                faults.push(`${fid}: R1 controls side by side are ${spread.toFixed(1)} px off one centre line in .${String(row.className).split(' ')[0]}: ${line.map(b => `${b.k.tagName.toLowerCase()}.${String(b.k.className).split(' ').slice(0, 2).join('.')} ${b.d.h}`).join(' | ')}`);
              }
              const f = line.find(b => b.k.matches(FIELD) && !b.k.matches('textarea'));
              if (f) {
                for (const b of line) {
                  if (b.k.matches(BTN) && !b.k.matches('.ibtn, .ghost')) {
                    out.fieldButton++;
                    if (Math.abs(b.d.h - f.d.h) > 0.5) {
                      faults.push(`${fid}: R1 a button beside a field is ${b.d.h} px, the field is drawn ${f.d.h} px (${String(b.k.className).split(' ')[0]} in .${String(row.className).split(' ')[0]})`);
                    }
                  }
                }
              }
            }
          }
        }
        return { faults, out };
      });
      f321.push(...r1.faults.slice(0, 40));
      if (scope === 'kit' && r1.out.fieldButton < 3) {
        f321.push(`R1 found only ${r1.out.fieldButton} buttons beside a field: the rule lost its subject`);
      }
      summary.v321.r1 = r1.out;

      // 4d. I11 (v3.2.1): compact kit drawn sizes, including .code-row button at 36 px on touch
      const i11 = await page.evaluate(({ isKitScope, compact }) => {
        const faults = [];
        const WANT = {
          mouse: {
            '.btn:not(.sm):not(.ibtn):not(.lrow-act):not(.utb-inbox):not(.to-ic)': [26, 9],
            '.btn.sm:not(.ibtn)': [22, 7],
            '.ibtn:not(.sm)': [26, null, 26],
            '.brand-btn': [26, 9],
            '.seg:not(.sm):not(.wrap) > button': [24, 8],
            '.t-sel-btn': [24, null],
            '.chip': [22, 7],
            '.sw': [26, null],
            '.t-date-box': [26, null],
            '.t-date-day': [26, null],
            '.menu-item': [26, null],
            '.t-sel-opt': [26, null],
          },
          touch: {
            '.btn:not(.sm):not(.ibtn):not(.lrow-act):not(.utb-inbox):not(.to-ic)': [32, 9],
            '.btn.sm:not(.ibtn)': [28, 7],
            '.ibtn:not(.sm)': [32, null, 32],
            '.brand-btn': [32, 9],
            '.seg:not(.sm):not(.wrap) > button': [32, 8],
            '.t-sel-btn': [32, null],
            '.chip': [24, 7],
            '.sw': [32, null],
            '.t-date-box': [36, null],
            '.t-date-day': [44, null],
            '.menu-item': [44, null],
            '.t-sel-opt': [44, null],
          },
        };
        if (compact) {
          const sizes = {
            ...WANT.mouse,
            '.btn:not(.sm):not(.ibtn):not(.lrow-act):not(.utb-inbox):not(.to-ic)': [24, 8],
            '.ibtn:not(.sm)': [24, null, 24],
            '.brand-btn': [24, 8],
            '.sw': [24, null],
            '.t-date-box': [24, null],
          };
          WANT.mouse = sizes;
          WANT.touch = sizes;
        }
        const vis = e => {
          const r = e.getBoundingClientRect();
          return r.width > 0 && r.height > 0 && getComputedStyle(e).visibility !== 'hidden';
        };
        const isTouch = e => Boolean(e.closest('.vp')?.hasAttribute('data-touch'));
        const fidOf = e => e.closest('[data-frame]')?.dataset.frame || '?';
        const seen = { mouse: {}, touch: {} };
        let codeRowTouchButtons = 0;
        for (const mode of ['mouse', 'touch']) {
          for (const [sel, [h, pad, w]] of Object.entries(WANT[mode])) {
            let n = 0;
            for (const e of document.querySelectorAll('#app .vp ' + sel)) {
              if (!vis(e) || isTouch(e) !== (mode === 'touch') || e.closest('.am3, .kbd-mock, .ph-dock, .split, [data-not-site], .tg') || e.matches('.split > *, .utb *, .sub-bar *, .lrow-act, .msg *')) continue;
              n++;
              const r = e.getBoundingClientRect();
              const cs = getComputedStyle(e);
              const hh = r.height;
              const isCodeRowTouchBtn = mode === 'touch' && e.matches('.code-row > :is(.btn, .brand-btn, .wait-act)');
              if (isCodeRowTouchBtn) codeRowTouchButtons++;
              const hw = isCodeRowTouchBtn && !compact ? 36 : h;
              const okH = sel === '.menu-item' || sel === '.t-sel-opt'
                ? hh >= h - 0.5 && (mode === 'touch' && !compact || hh <= h + 18.5)
                : Math.abs(hh - hw) <= 0.5;
              if (!okH) {
                faults.push(`${fidOf(e)}: I11 ${sel.split(':')[0]} “${(e.textContent || e.getAttribute('aria-label') || '').trim().slice(0, 18)}” is ${hh.toFixed(1)} px high with ${mode === 'touch' ? 'touch' : 'a mouse'}, not ${hw}`);
              }
              if (pad !== null && !e.matches('.ibtn, .to-ic') && Math.abs(parseFloat(cs.paddingLeft) - pad) > 0.5) {
                faults.push(`${fidOf(e)}: I11 ${sel.split(':')[0]} has ${cs.paddingLeft} of inner padding, not ${pad}px`);
              }
              if (w && Math.abs(r.width - w) > 0.5) {
                faults.push(`${fidOf(e)}: I11 ${sel.split(':')[0]} is ${r.width.toFixed(1)} px wide, not ${w}`);
              }
            }
            seen[mode][sel.split(':')[0]] = n;
            if (isKitScope && !n) faults.push(`I11 no ${sel.split(':')[0]} was measured with ${mode === 'touch' ? 'touch' : 'a mouse'}`);
          }
        }
        const TOK = {
          '--ctl-h': ['26px', '32px'],
          '--ctl-pad': ['9px', '9px'],
          '--inp-h': ['26px', '36px'],
          '--seg-h': ['24px', '32px'],
          '--chip-h': ['22px', '24px'],
          '--row-h': ['26px', '44px'],
          '--day-h': ['26px', '44px'],
          '--hit': ['44px', '44px'],
        };
        if (compact) {
          for (const [name, size] of Object.entries({
            'ctl-h': 24, 'ctl-pad': 8, 'inp-h': 24, 'seg-h': 24, 'chip-h': 22,
            'row-h': 26, 'day-h': 26, 'tab-h': 24, 'tab-pad': 8, 'bar-h': 40,
          })) TOK['--' + name] = [size + 'px', size + 'px'];
        }
        const mv = document.querySelector('#app .vp:not([data-touch])');
        const tv = document.querySelector('#app .vp[data-touch]');
        for (const [k, [m, t]] of Object.entries(TOK)) {
          if (mv && getComputedStyle(mv).getPropertyValue(k).trim() !== m) {
            faults.push(`I11 ${k} is ${getComputedStyle(mv).getPropertyValue(k).trim()} at a desk, not ${m}`);
          }
          if (tv && getComputedStyle(tv).getPropertyValue(k).trim() !== t) {
            faults.push(`I11 ${k} is ${getComputedStyle(tv).getPropertyValue(k).trim()} on touch, not ${t}`);
          }
        }
        return { faults, seen, codeRowTouchButtons };
      }, { isKitScope: scope === 'kit', compact });
      f321.push(...i11.faults.slice(0, 40));
      if (scope === 'kit' && i11.codeRowTouchButtons < 1) {
        f321.push('I11 measured 0 touch .code-row buttons');
      }
      summary.v321.i11 = { codeRowTouchButtons: i11.codeRowTouchButtons, measured: i11.seen };

      // 4e. v3.2.4 version-scoped rules (DESIGNER-SPEC-3.2.4 §5, #819): System, Machine and Previews draw only
      //     what OS already reads (PES-Y, PES-V); Work draws owner-step parts inline (#789 R2/R3) and
      //     computes 14-day shipped totals from dashboard.shipped14. Scoped strictly to v3.2.4 decks so
      //     existing v3.2.3 deck and URL behavior stays untouched.
      if (deckMode && deckVersion === 'v3.2.4') {
        const f324 = [];
        const siteSink = htmlText.split(SITE_NODES_SOURCE).length - 1;
        if (siteSink !== 1 || !htmlText.includes('useSink(DECK_SITE.nodes);')) {
          f324.push(`v3.2.4 deck does not pass CESite.nodes, byte for byte, as its sink (found ${siteSink})`);
        }
        const pagesFile = join(deckRoot, 'shared', 'v3.2.4-pages.js');
        const pagesMark = '// ---- e-pages, byte for byte ----\n';
        const pagesText = readFileSync(pagesFile, 'utf8');
        const markIdx = pagesText.indexOf(pagesMark);
        const pagesHead = markIdx < 0 ? '' : pagesText.slice(0, markIdx);
        const pagesBody = markIdx < 0 ? '' : pagesText.slice(markIdx + pagesMark.length);
        if (markIdx < 0 || !pagesHead.includes('REFERENCE MARKUP. The site never loads this file.')) {
          f324.push('v3.2.4-pages.js does not open with the reference-markup header');
        }
        const at = htmlText.indexOf(pagesBody);
        if (!pagesBody || at < 0 || htmlText.indexOf(pagesBody, at + 1) >= 0) {
          f324.push('shared/v3.2.4-pages.js is not the deck\'s e-pages part, byte for byte');
        }
        const W9 = [3440, 2560, 1920, 1440, 1024, 768, 750, 411, 390];
        const drawn = await page.evaluate(
          widths => Object.fromEntries(['system', 'machine', 'previews', 'work'].map(
            k => [k, widths.map(w => [w, String(window.devRenovation.pageFrom(k, w, null, 1))])],
          )),
          W9,
        );
        const v324Res = await page.evaluate(drawnPages => {
          const out = { faults: [], counts: { pages: 0, findings: 0, judged: 0, ownerCmds: 0, expired: 0, ownerSteps: 0, regions: 0 } };
          const F = out.faults;
          const P = new DOMParser();
          const HINT_KEYS = ['relay/custody', 'relay/identity', 'relay/token', 'dev/release', 'admin/store'];
          const roots = [];
          for (const [k, list] of Object.entries(drawnPages)) {
            for (const [w, html] of list) roots.push([`${k}@${w}`, k, P.parseFromString(html, 'text/html').body]);
          }
          for (const [sec, k] of [['sec-system', 'system'], ['sec-machine', 'machine'], ['sec-previews', 'previews']]) {
            for (const f of document.querySelectorAll(`#${sec} [data-frame]`)) roots.push([f.dataset.frame, k, f]);
          }
          for (const [id, k, r] of roots) {
            out.counts.pages++;
            const pageEl = r.querySelector('.page') || r;
            const t = pageEl.textContent.replace(/\s+/g, ' ');
            const body = (pageEl.querySelector('.dash') || pageEl).textContent.replace(/\s+/g, ' ');
            if (k === 'system' || k === 'machine') {
              if (r.querySelector('.lat-chip, .lat-chip-btn, .lat-sheet, section.lat, [data-lat], .lat-mini')) {
                F.push(`${id}: S1 a latency chip, graph, meter or sheet is drawn`);
              }
              for (const [re, what] of [
                [/\b\d+ ?ms\b/, 'an ms number'],
                [/full in about/, '"full in about"'],
                [/\bsweeps\b/, '"sweeps"'],
                [/live ·/, '"live ·"'],
                [/\blive\b/i, 'the word live'],
                [/forecast/i, 'a forecast'],
                [/TLS 64|64 days|64 d\b/, 'a certificate countdown'],
                [/hub · healthy|\bhealthy\b/, 'a "healthy" verdict'],
                [/2 clients/, 'Orca clients'],
                [/staged none/, '"staged none"'],
                [/worth a look/, '"worth a look"'],
                [/handled by agents|has the update planned|is watched/, 'a who-line'],
              ]) {
                if (re.test(t)) F.push(`${id}: S1 ${what} on ${k}`);
              }
              if (!/read \d\d:\d\d/.test(t) || [...r.querySelectorAll('button')].filter(b => /^Refresh$/.test(b.textContent.trim())).length !== 1) {
                F.push(`${id}: S2 no "read HH:MM" and one Refresh button`);
              }
              for (const c of r.querySelectorAll('[data-finding]')) {
                out.counts.findings++;
                if (/^judged \d\d:\d\d$/.test(c.querySelector('[data-judged]')?.textContent.trim() || '')) out.counts.judged++;
                else F.push(`${id}: S3 ${c.dataset.finding} carries no judged time`);
                const cmd = c.querySelector('.part-cmd-box');
                if (cmd) {
                  out.counts.ownerCmds++;
                  if (!HINT_KEYS.includes(c.dataset.finding)) F.push(`${id}: S3 ${c.dataset.finding} shows a command ce-monitor has no owner hint for`);
                } else if (HINT_KEYS.includes(c.dataset.finding)) {
                  F.push(`${id}: S3 ${c.dataset.finding} has an owner hint but no command`);
                }
              }
              const nl = r.querySelector('[data-needs-look]');
              if (nl && nl.dataset.needsLook === 'not-collected' && (r.querySelector('[data-finding]') || /Nothing needs a look/.test(t))) {
                F.push(`${id}: S3 findings not collected but the page guesses`);
              }
            }
            if (k === 'machine') {
              const gone = [...r.querySelectorAll('.psi-th, .p-rule, [data-fluid-chart="ram24h"], #ram24h, .mem-row, [data-mem-box], .tmap, [data-tmap-box], .live-dot')]
                .filter(n => !n.closest('.utb-status'));
              if (gone.length) F.push(`${id}: M1 a removed Machine part is drawn: ${gone[0].className || gone[0].id}`);
              for (const [re, what] of [
                [/under pressure|elevated|struggling|\bcalm\b/i, 'a pressure verdict'],
                [/Where the space goes|Biggest files|partial scan|scanned/, 'the space scan'],
                [/Show 6 more|Memory by/, 'memory by service or tool'],
                [/every 2 min|24 h/, 'a trend or schedule'],
              ]) {
                if (re.test(t)) F.push(`${id}: M1 ${what}`);
              }
              if (r.querySelectorAll('.psi-card').length !== 3) {
                F.push(`${id}: M1 ${r.querySelectorAll('.psi-card').length} pressure readings, 3 expected`);
              }
            }
            if (k === 'previews') {
              for (const [re, what] of [
                [/\b(healthy|failing|starting|Answered OK|Returning \d{3}|Waiting for the first answer)\b/, 'a health word'],
                [/What it is|Builder|crash log/, 'the story'],
                [/TLS|64 days|64d/, 'a certificate countdown'],
                [/\blocal\b.*\bedge\b/, 'the local and edge dots'],
                [/· public$|running · public/, 'a status verdict'],
              ]) {
                if (re.test(body)) F.push(`${id}: P1 ${what} on Previews`);
              }
              if (r.querySelector('.prev-card .st')) F.push(`${id}: P1 a card carries a status pill`);
              for (const c of r.querySelectorAll('.prev-card')) {
                if (c.classList.contains('is-expired')) {
                  out.counts.expired++;
                  if (c.querySelector('a.card-open-btn')) F.push(`${id}: P2 an expired preview has an Open button`);
                  if (!/expired, awaiting cleanup/.test(c.textContent)) F.push(`${id}: P2 an expired preview does not say "expired, awaiting cleanup"`);
                } else {
                  const a = c.querySelector('a.card-open-btn');
                  if (!a || !/^https:\/\//.test(a.getAttribute('href') || '')) F.push(`${id}: P2 Open does not go to the preview's address`);
                }
              }
              const running = r.querySelectorAll('.prev-card:not(.is-expired)').length;
              const stw = pageEl.querySelector('.utb')?.textContent || t;
              if (r.querySelector('.prev-card') && !new RegExp(`Previews · ${running} running`).test(stw)) {
                F.push(`${id}: P2 the top bar does not count ${running} running`);
              }
            }
            if (k === 'work') {
              for (const c of r.querySelectorAll('[data-owner-step]')) {
                out.counts.ownerSteps++;
                const n = q => c.querySelectorAll(q).length;
                if (n('[data-part="instruction"]') < 1 || n('[data-part="command"]') < 1 || n('[data-part="prompt"]') < 1) {
                  F.push(`${id}: W1 the owner step does not draw its parts by kind`);
                }
                if ([...c.querySelectorAll('[data-part="command"]')].some(x => !/where:/.test(x.textContent) || !/Copy command/.test(x.textContent))) {
                  F.push(`${id}: W1 a command has no where or "Copy command"`);
                }
                if ([...c.querySelectorAll('[data-part="prompt"]')].some(x => !/Copy prompt · for /.test(x.textContent))) {
                  F.push(`${id}: W1 a prompt has no "Copy prompt · for <to>"`);
                }
                const tw = c.querySelector('[data-typed-word] kbd');
                if (!tw || tw.textContent !== 'DRAINED' || c.querySelector('input[value], textarea')) {
                  F.push(`${id}: W1 DRAINED is not a word to type`);
                }
                if (/Open step/.test(c.textContent)) F.push(`${id}: W1 the owner step still has "Open step"`);
                const box = c.closest('.wait-scroll.t-scroll');
                if (!box || !/max-height:\s*\d+px/.test(box.getAttribute('style') || '') || box.getAttribute('role') !== 'region') {
                  F.push(`${id}: W1 the waiting cards are not in a capped region that scrolls`);
                }
              }
              if (!r.querySelector('[data-owner-step]')) F.push(`${id}: W1 no owner step drawn`);
              const days = window.devRenovation.fixtures().dashboard.shipped14.map(d => d[2] + d[3]);
              const tot = days.reduce((x, y) => x + y, 0);
              const best = Math.max(...days);
              if (!t.includes(`${tot} in 14 days`)) F.push(`${id}: W2 the Shipped today tile does not read "${tot} in 14 days"`);
              const sp = r.querySelector('[aria-label="Shipped per day"] .hd-r');
              if (sp && sp.textContent.trim() !== `${tot} total · best day ${best}`) {
                F.push(`${id}: W2 the Shipped per day header reads "${sp.textContent.trim()}"`);
              }
            }
          }
          const T = id => document.querySelector(`[data-frame="${id}"]`)?.textContent.replace(/\s+/g, ' ') || '';
          for (const [id, re] of [
            ['14.A-1440-ok', /Nothing needs a look/],
            ['14.A-1440-deg', /Needs a look 3/],
            ['14.A-1440-nc', /Needs a look · not collected/],
            ['14.A-1440-laptop-2', /offline · seen 14:04/],
            ['14.A-1440-nck', /not checked/],
            ['14.L-1440', /laptop-2.*offline · seen 14:04.*read 16:18/],
            ['14.L-411', /laptop-2.*Seen.*14:04.*Read.*16:18/],
            ['14.E-1440', /valid for at least 14 more days.*judged 16:12/],
            ['14.M-stress-1440', /os ?judged 16:14 ?disk space on \/home · 93\.0% used \(42\.70 GiB free\)/],
            ['14.M-part-1440', /\/home is part of \//],
            ['14.M-nohome-1440', /\/home: not collected/],
            ['14.M-nomem-1440', /Memory pressure ?not checked/],
            ['15.X-1440', /expired, awaiting cleanup/],
            ['15.N-1440', /Previews · not collected/],
            ['15.0-1440', /No previews running/],
          ]) {
            if (!re.test(T(id))) F.push(`${id}: the state does not show ${re}`);
          }
          if (document.querySelector('[data-frame="14.L-411"] [data-node="laptop-2"]:not(.sheet)')) {
            F.push('14.L-411: below 600 px the node detail is not a sheet');
          }
          if (document.querySelector('[data-frame="14.E-1440"] [data-node="edge"]')?.textContent.match(/\d+ days? left/)) {
            F.push('14.E-1440: the certificate shows a countdown');
          }
          for (const f of document.querySelectorAll('[data-frame$=".work"], [data-frame^="1.N-"], [data-frame^="2.S-"]')) {
            for (const reg of f.querySelectorAll('.wait-scroll.t-scroll')) {
              out.counts.regions++;
              const top0 = reg.scrollTop;
              reg.scrollTop = 0;
              const R = reg.getBoundingClientRect();
              if (R.height) {
                for (const c of reg.querySelectorAll('.wait-card')) {
                  const cr = c.getBoundingClientRect();
                  const b = c.querySelector(':scope > .brand-btn, :scope > .wait-act');
                  if (b && cr.top < R.bottom - 1 && b.getBoundingClientRect().bottom > R.bottom + 0.5) {
                    F.push(`${f.dataset.frame}: W3 "${b.textContent.trim()}" sits below the waiting panel's cap`);
                  }
                }
              }
              reg.scrollTop = top0;
            }
          }
          return out;
        }, drawn);
        f324.push(...v324Res.faults);
        if (!v324Res.counts.judged || v324Res.counts.judged !== v324Res.counts.findings) {
          f324.push(`S3 ${v324Res.counts.judged} of ${v324Res.counts.findings} findings carry a judged time`);
        }
        f321.push(...f324.slice(0, 80));
        summary.v324 = {
          siteSink,
          pagesBytes: Buffer.byteLength(pagesText),
          counts: v324Res.counts,
        };
      }

      if (compact) {
        if (!deckMode) {
          const touch = await compactTouchLayout(page);
          summary.v325 = { k2: touch.n };
          faults.push(...touch.faults);
          if (scope === 'kit' && !touch.n.controls) faults.push('K2 no touch controls were measured');
        }
        const kit = await compactKitLayout(page, { deckMode, kitScope: scope === 'kit' });
        summary.v326 = kit.n;
        faults.push(...kit.out);
      }

      // 5. C25 alignment sweep (via pinned byte-equal align-check.mjs; passes original filesystem path in deck mode)
      const alignRes = await runAlignCheck(browser, deckMode ? targetPath : targetUrl);
      summary.v31.c25 = {
        controls: alignRes.counts.controls,
        frames: alignRes.counts.frames,
        moved: alignRes.counts.moved,
        faults: alignRes.faults.length,
      };
      if (alignRes.faults.length) {
        faults.push(...alignRes.faults.slice(0, 40).map(f => `C25 ${f}`));
      }

      // 6. v3.2.1 escape check (via pinned byte-equal escape-check.mjs + escape-calls.json using served/verified bytes)
      if (helpersText && agentMapText) {
        const escRes = await runEscapeCheck(browser, {
          helpersContent: helpersText,
          agentMapContent: agentMapText,
        });
        summary.v321.escape = {
          engineSource,
          helpers: escRes.helpers,
          writeMarkup: escRes.markup,
          hostileCalls: escRes.calls,
          threw: escRes.threw,
          leaks: escRes.leaks.length,
          sinkCalls: escRes.sinkCalls,
          mapFields: escRes.map && escRes.map.fields,
          mapDraws: escRes.map && escRes.map.draws,
        };
        f321.push(...escRes.faults.slice(0, 40));
      } else {
        f321.push('escape check skipped: missing served helpers or agent-map bytes');
      }

      const diagAll = diag.all();
      summary.diagnostics = diag.counts();
      if (diagAll.length) faults.push(...diagAll);
      faults.push(...f321);

      if (faults.length) {
        console.error(`layout-check violations (${faults.length}):\n${faults.slice(0, 120).join('\n')}`);
        return 1;
      }
      console.log(JSON.stringify(summary, null, 1));
      return 0;
    } finally {
      await ctx.close();
    }
  } finally {
    await browser.close();
  }
}

async function main() {
  const [cmd, ...rest] = process.argv.slice(2);
  let code = 2;
  if (cmd === 'layout') code = await cmdLayout(rest);
  else if (cmd === 'align') code = await cmdAlign(rest);
  else if (cmd === 'escape') code = await cmdEscape(rest);
  else {
    console.error('usage: node tests/ui/run-checkers.mjs <layout|align|escape> [args...]');
    code = 2;
  }
  process.exitCode = code;
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  try {
    await main();
  } catch (err) {
    console.error(String(err?.stack || err));
    process.exitCode = 1;
  }
}
