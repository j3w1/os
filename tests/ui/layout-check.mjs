// Playwright layout + SPEC-2e (D12–D48, items 24–38) checks + PNG capture for dev-renovation v3.2.1.
// v3.2.1 is v3.2 minus unused and legacy code (D83), with helpers that escape their arguments and a button beside a field on
// the field's centre line: see the block "v3.2.1" below, escape-check.mjs, and the v3.2 checker kept in tools-v3.2/.
// Every earlier check is kept; v3.0 added all nine viewports, clipped text, overlapping controls and the Agent Map;
// v3.1 adds the pointer rule (A1), wide-screen width use (A2), dispatch colour (A3), real commands (A4), counts (A5),
// pill placement (A6), and D52–D57 (Telegram white, chart colours, popovers, scrollbar, select width, animation).
// v3.1.1 adds C21 (README art on black), C22 (packets 1200–2800 ms, two in flight at most), C23 (the served face), C25 (alignment
// sweep, in align-check.mjs), C26 (glyph shapes at cap height, one glyph per state), C27 (plain words), C28 (map → log → legend),
// C29 (kit gaps) and C30 (queue and holds panel, seat health marks). The glyph rules now read a shape's class, not a character.
// v3.2 adds A (Needs you inbox: one count in the bar, on the Dashboard and in the list), B (routes, fallback and silent marks),
// C (since you last looked), D (quota forecast), E (review rounds and time per stage), F (links from Telegram and the landing),
// G1–G4 (list row, thumbnail and lightbox, two-handle range, document editor), H1 (role marks as shapes), H2 (the words of v3.1.1
// stay) and H3 (a button's icon keeps the button's size wherever it sits). The v3.1.1 checker is kept in tools-v3.1.1/.
// For served-page checks, run node tests/ui/run-checkers.mjs layout --url <loopback-url>.
import assert from 'node:assert/strict';
import { alignmentCheck } from './align-check-v3.2.4.mjs';
import { escapeCheck, SITE_SINK, SITE_NODES } from './escape-check-v3.2.3.mjs';
import { createHash } from 'node:crypto';
import { existsSync, readFileSync } from 'node:fs';
import { mkdir, readFile } from 'node:fs/promises';
import { createRequire } from 'node:module';
import { homedir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const dir = dirname(fileURLToPath(import.meta.url));
const args = process.argv.slice(2);
const capture = args.includes('--capture');
const targetArg = args.find(a => !a.startsWith('--')) || join(dir, 'versions', 'v3.2.1.html');
const targetPath = resolve(targetArg);
// Captures go into a folder named for their version.
const outDir = join(dir, (targetPath.match(/(v\d+(?:\.\d+)+)\.html$/) || [, 'v3.2.1'])[1]);
const VERSION_LABEL = (targetPath.match(/(v\d+(?:\.\d+)+)\.html$/) || [, 'v3.2.4'])[1];
// v3.2.4: a batch publishes only the shared files it changes; a file it did not change is read from the version that last did
const SVof = n => existsSync(join(dir, 'shared', `${VERSION_LABEL}-${n}`)) ? VERSION_LABEL : ['v3.2.3', 'v3.2.2'].find(v => existsSync(join(dir, 'shared', `${v}-${n}`)));

const require = createRequire(join(process.env.PLAYWRIGHT_SOURCE || process.cwd(), 'package.json'));
const { chromium } = require(process.env.PLAYWRIGHT_CORE || 'playwright-core');

const htmlText = await readFile(targetPath, 'utf8');
const sha256 = createHash('sha256').update(htmlText).digest('hex');

// 1. Verify ALL earlier versions remain byte-identical
const expectedPrior = {
  'v1.0.html': '39dc7936e20e62591c40edcf4b8723a14726cda23fc0f82e7dd004ce300cf7e0',
  'v2.0.html': '1dd37ca09158ae335afc0a0ddc6c6b302890c37265d977150ede141afa123580',
  'v2.1.html': '0552156703c8e8299bd1014a12cf079b4275d533a57d56a45c01312ebde67536',
  'v2.2.html': '578613244345747d71bc2194e0394f82223ecaf52e73697327bdff8275a1b004',
  'v2.3.html': '3ec1fcdfe148708f9a539a2fdb53a1d5ad65adefb98f89c27a394c775d297472',
  'v2.4.html': 'cba8876eba138770c2299bf72e29a1e774f7f2a28176cf8098d008b0d73b4b6b',
  'v2.5.html': '3c1bad9b188299b779e5aabbada4a030e83b706642698b840e317e85c86f96a6',
  'v2.6.html': '12c9acdd51d7448f53b98d2fbd426a37f406d968c12a8b492c9fc060fa91290c',
  'v2.7.html': 'e4fcc994a1452f5ab00e232a3d762d50c9f885291083d2f0a16ff0a8014505af',
  'v3.0.html': '3612e7e87d6bf0f9590fb9ee44b475c81acd914d70c3bb0acc410c7ade816631',
  'v3.1.html': 'a7849ec3f10fa956edb68e69bcb9e932c093ab04e397bb4a64f524837e9854c6',
  'v3.1.1.html': 'b391aaf48b1818f70dc9adb0616778f52d4b41a3d8f2adfc148a56ff01b271ab',
  'v3.1.2.html': '9f58e14b2136b4b9b2a5a4168d90884b109785ef3ee5e02dd2ede3b8372397da',
  'v3.2.html': '8c3eac06d1222f72dfa25baea3f5524e0dbd2cf128509e88cc36b3be33c9be75',
  // v3.2.3: v3.2.1 and v3.2.2 are pinned too
  'v3.2.1.html': '8ee9cf16da10b8edc06289c701b7282ffd8b19c3d1c607a1df9d98b3ed7d18de',
  'v3.2.2.html': '6961edc8d271eb3340b96e2b379fcb9a0d479d4c8d5583c1bb9752299d73f13b',
  'v3.2.3.html': 'ea3a9448318997bb43dac879b341f5f05c801103b15c2bee925d4e2c2ced430b',
};
const untouchedVersions = {};
for (const [fn, exp] of Object.entries(expectedPrior)) {
  const got = createHash('sha256').update(await readFile(join(dir, 'versions', fn))).digest('hex');
  assert.equal(got, exp, `${fn} was modified!`);
  untouchedVersions[fn] = got;
}
// v3.2: the shared files the contract pins for v3.1.1 stay byte-identical too
const expectedSharedPrior = {
  'v3.1.1-agent-map.js': '5660b3e47c2a6e007e254227752e197a72548380b6d0e19fd7dba964b316119f',
  'v3.1.1-font.css': '97f3ea358183fb40e7801acf9cd4bc6a4e9770b6b326b1611f4bdf7bb9d37949',
  'v3.1.1-helpers.js': 'f7ba7869bf026606d79df32c6a358b8dfd1a2abb92c6e6f8f726db30fb25388a',
  'v3.1.1-icons.svg': 'a10fcb8c03e3b454e19ccc2e13c82e11f99173eb5a6a434b9d368b41c618f525',
  'v3.1.1-ui.css': '14bd7a54a78dbcc79f322f3578394ab5bb3db7c8b4bb993dc01ac0e38cb6b25b',
  'v3.1.2-agent-map.js': 'd9d4241ffc7d55d64822b869c8ef07027344cd14cb91519cbf2da6a4331c21dd',
  'v3.1.2-font.css': '97f3ea358183fb40e7801acf9cd4bc6a4e9770b6b326b1611f4bdf7bb9d37949',
  'v3.1.2-helpers.js': '5adb941545bb6ff7127378b02b0f85c962b8a9d0c6e54aa559d329ab6c013742',
  'v3.1.2-icons.svg': 'df68bb3e25194e8569d1318b516da4fa76980e07ce06b2da86de1babb5876331',
  'v3.1.2-ui.css': '3ad1ef2771aefc3bca1b5c11ead8f51e8755d70d59ea9d542caea548f3736e48',
  'v3.2-agent-map.js': '6798e2f8c44821824a3db98ba78840c665bd1726ba84e1c21184ba0a027389b2',
  'v3.2-font.css': '97f3ea358183fb40e7801acf9cd4bc6a4e9770b6b326b1611f4bdf7bb9d37949',
  'v3.2-helpers.js': '9d71b53242afed4a5b908ff5d287665abf84a1c0487e1da83ac80e57718fee6f',
  'v3.2-icons.svg': '8bd94f8784b8774d3b1fa503d03a8cd2415ce1c6957f7f9d18e30c9bc6a9cdf4',
  'v3.2-ui.css': '7b60d1632605e01244eac9dad9b2d1c72d1c858ec5cb25540fbff6ecb204600f',
  'v3.2.1-agent-map.js': '0e02fe6f3f1750d092223e27e1c2a14409c0da1d4ff41345f680b71db85f9a21',
  'v3.2.1-font.css': '97f3ea358183fb40e7801acf9cd4bc6a4e9770b6b326b1611f4bdf7bb9d37949',
  'v3.2.1-helpers.js': '100f51b5ee96b231b02f735d2c482c7555d907fb50e65bac20fd892b394e62cf',
  'v3.2.1-icons.svg': '8bd94f8784b8774d3b1fa503d03a8cd2415ce1c6957f7f9d18e30c9bc6a9cdf4',
  'v3.2.1-ui.css': 'c175136b519465755edbf84bc70c92fc72733e5b5aa9fea3fa36f77710d6b9e5',
  'v3.2.2-agent-map.js': '0e02fe6f3f1750d092223e27e1c2a14409c0da1d4ff41345f680b71db85f9a21',
  'v3.2.2-font.css': '97f3ea358183fb40e7801acf9cd4bc6a4e9770b6b326b1611f4bdf7bb9d37949',
  'v3.2.2-helpers.js': '57ffb52306b31c16c55d41a4889a5132c18edcc97417ed5e439c0ad8b83811f6',
  'v3.2.2-icons.svg': '8bd94f8784b8774d3b1fa503d03a8cd2415ce1c6957f7f9d18e30c9bc6a9cdf4',
  'v3.2.2-ui.css': 'c175136b519465755edbf84bc70c92fc72733e5b5aa9fea3fa36f77710d6b9e5',
  'v3.2.3-agent-map.js': '903b33d878560c48526708b589d97b2233a99988bdff0ac28aa9f57a4246c91f',
  'v3.2.3-font.css': '97f3ea358183fb40e7801acf9cd4bc6a4e9770b6b326b1611f4bdf7bb9d37949',
  'v3.2.3-helpers.js': '0a46b6c88016c7189986c2dd6501b0574ec2d54105e1c638651e962397e99e81',
  'v3.2.3-icons.svg': 'b3fd1a9c84a71e77d93bbc9b68efd2fb90ba1b1c0e5b523d16d50e8137894eea',
  'v3.2.3-ui.css': 'aea2b8641319d61dbe70d49f42321211a02345e37123726b86728544e4dd6a84',
  'v3.2.3-pages.js': '750011d1aa4bcd45dd97aed03f9df3bb9135c1ab33048db1a02f53fa0529f546',
};
for (const [fn, exp] of Object.entries(expectedSharedPrior)) {
  const got = createHash('sha256').update(await readFile(join(dir, 'shared', fn))).digest('hex');
  assert.equal(got, exp, `shared/${fn} was modified!`);
}

// 2. D21 + D22 + D23 + D31 + D34 + D38 + D44 colour whitelist
const tokensCss = await readFile(join(dir, 'theme', 'tokens-main.css'), 'utf8');
const rootOnly = tokensCss.split(/\[data-profile=/)[0];
const allowedHexes = new Set([
  ...[...rootOnly.matchAll(/#[0-9a-f]{6}\b/gi)].map(m => m[0].toLowerCase()),
  // D22 / D31 AI provider brand marks (only inside [data-identity])
  '#d97757', '#ffffff', '#3186ff',
  // D34 / D38 Waiting / Sign-in brand marks (only inside [data-identity])
  '#26a5e4',
  // D44 GitHub merged purple (ONLY on merged icon + word inside [data-identity="git-merged"])
  '#a371f7',
  // D23 approved Agent Map v11.2 palette (only inside [data-identity="agent-map"])
  '#a08f90', '#6e5f60', '#3b2b2c', '#7a5d5f', '#94838a',
  '#b794f6', '#2fd0c0', '#9fded6', '#4cc9f0', '#a9e2f5', '#c9d1e3', '#f5c08a',
  '#d4c6c6', '#ab353b', '#96808a', '#765a5d', '#5c4648', '#f3e9dc', '#c8605a', '#fff6ec',
  '#3d8bff', '#b3c3ff', '#ff2d78', '#ff9cb1', '#3fcf85', '#b0ecca', '#d47ae8', '#efc6f6', '#9b7df5', '#d4c8fb',
]);
const forbiddenStrings = [
  '#86a46f', '#c9973f', '#7e9ebb', 'data-profile="extended"',
  '--host edge', 'preview edge expire --dry-run',
  'w-412', 'w-900', 'cloudflare', '<select',
  // D43: Previews helper, CLI Copy boxes on Previews / Machine Care removed
  'new preview helper', 'omctl preview plan', 'omctl preview apply', 'omctl preview down',
  'omctl host check', 'du -xhd2',
  // b2b76be6: scrollbar is no longer pending
  'scrollbar (pending)', 'scrollbar pending',
];
for (const bad of forbiddenStrings) {
  assert(!htmlText.toLowerCase().includes(bad.toLowerCase()), `Forbidden string "${bad}" found in ${targetPath}`);
}
// D55 (j3w1, Thu 3 Dec) changed two of these on purpose: the thumb darkens on hover (#9e231f, was #e53935), and the
// ::-webkit-scrollbar rules are no longer wrapped in @supports not (scrollbar-color: auto), which made Chromium skip them.
for (const reqSb of ['--sb-track: #000000', '--sb-thumb: #c81a1a', '--sb-thumb-hover: #9e231f', 'scrollbar-width: thin', '@supports not selector(::-webkit-scrollbar)']) {
  assert(htmlText.includes(reqSb), `Missing j3w1/theme b2b76be6 scrollbar rule "${reqSb}" in ${targetPath}`);
}

// v3.2 (G2): the two sample pictures stand in for photographs (a box, a vase), so their pixels are not theme colours. They are
// allowed in one marked place only, the picture sources between the two "sample-pictures" comments; anywhere else they still fail.
const SAMPLE_PICTURE_HEXES = ['#b8956a', '#f2ede2', '#1a1a1a', '#8f8a84', '#6f6a65', '#55514d', '#f4f1ec', '#d6d1ca', '#c2bdb6'];
const picA = htmlText.indexOf('/* sample-pictures:start */'), picB = htmlText.indexOf('/* sample-pictures:end */');
assert(picA > 0 && picB > picA && htmlText.indexOf('/* sample-pictures:start */', picA + 1) < 0, 'the sample pictures are not marked once by /* sample-pictures:start */ … /* sample-pictures:end */');
const picBlock = htmlText.slice(picA, picB), outsidePics = htmlText.slice(0, picA) + htmlText.slice(picB);
assert(/^\/\* sample-pictures:start \*\/\s*const PIC = \{/.test(picBlock) && !/[^.\w](style|class|color|background)\s*[:=]\s*["'`]?#/.test(picBlock.replace(/<svg[\s\S]*?<\/svg>/g, '')), 'the sample-pictures block holds something other than the PIC picture sources');
for (const h of SAMPLE_PICTURE_HEXES) { assert(!allowedHexes.has(h), `sample picture hex ${h} is a theme colour; drop it from the list`); assert(!outsidePics.toLowerCase().includes(h), `sample picture colour ${h} is used outside the sample pictures`); }
const htmlHexes = [...new Set([...outsidePics.matchAll(/#[0-9a-f]{6}\b/gi)].map(m => m[0].toLowerCase()))];
const pictureHexes = [...new Set([...picBlock.matchAll(/#[0-9a-f]{6}\b/gi)].map(m => m[0].toLowerCase()))].filter(h => !allowedHexes.has(h));
assert.deepEqual(pictureHexes.filter(h => !SAMPLE_PICTURE_HEXES.includes(h)), [], 'a sample picture uses a colour that is not on its list');
const unknownHexes = htmlHexes.filter(h => !allowedHexes.has(h));
assert.deepEqual(unknownHexes, [], `Unlisted off-theme hexes found: ${unknownHexes.join(', ')}`);

const browser = await chromium.launch({ executablePath: process.env.CHROMIUM || '/usr/bin/chromium' });
const summary = {
  target: targetPath,
  sha256,
  untouchedVersions,
  hexesAudited: htmlHexes.length,
  unlistedHexes: unknownHexes.length,
  viewports: {},
  framesChecked: 0,
  sectionsPresent: 0,
  buttonsCheckedD19: 0,
  hitAreas44VerifiedD29: 0,
  amberBordersAfterD32: 0,
  nestedColoredBordersD32: 0,
  identityLeaksOutsideScopeD22: 0,
  d34BrandButtonsChecked: 0,
  d34MinContrast: null,
  d35ChartsChecked: 0,
  d36SegmentsChecked: 0,
  d36BarValuesVisible: 0,
  d38ZeroCloudflarePassed: true,
  d39FullRowChartPassed: false,
  d40ListsPassed: false,
  d41IdeaBPassed: false,
  d42ThemeControlsPassed: false,
  d43ReadFirstPassed: false,
  d44LockedChoicesPassed: false,
  d45AlignedRowsChecked: 0,
  d46WorkingReviewMarksPassed: false,
  d47TypedPartsPassed: false,
  d48UrlsVerified: 0,
  d48UpdatingStatePassed: false,
  scrollbarB2b76be6Passed: false,
  item28ChecksPassed: false,
  agentMapLiveComets: 0,
  captures: [],
};

try {
  const page = await browser.newPage({ viewport: { width: 1440, height: 960 }, colorScheme: 'dark' });
  const errors = [];
  page.on('pageerror', e => errors.push(e.message));
  await page.route(/^https?:/, r => r.abort());
  // ?still switches the Agent Map autoplay (D57) off, so every static check below reads a frozen page; autoplay has its own test
  await page.goto(pathToFileURL(targetPath).href + '?still'); await page.evaluate(() => document.fonts.ready);
  await page.evaluate(() => document.fonts.ready);

  for (const width of [411, 750, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    await page.locator('[data-scale="fit"]').click();
    await page.waitForTimeout(80);
    const fitOverflow = await page.evaluate(() => ({
      scrollW: document.documentElement.scrollWidth,
      innerW: window.innerWidth,
    }));
    assert(fitOverflow.scrollW <= fitOverflow.innerW + 1, `Outer fit overflow at ${width}px: ${fitOverflow.scrollW} > ${fitOverflow.innerW}`);

    await page.locator('[data-scale="act"]').click();
    await page.waitForTimeout(100);

    const res = await page.evaluate(() => {
      const faults = [];
      const visible = el => {
        if (!el) return false;
        const r = el.getBoundingClientRect();
        if (r.width === 0 || r.height === 0) return false;
        const s = getComputedStyle(el);
        return s.display !== 'none' && s.visibility !== 'hidden';
      };

      const parseRgb = str => {
        const m = (str || '').match(/rgba?\(\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)(?:\s*,\s*([\d.]+))?\s*\)/i);
        if (!m) return null;
        return { r: +m[1], g: +m[2], b: +m[3], a: m[4] === undefined ? 1 : +m[4] };
      };
      const relLum = ({ r, g, b }) => {
        const toLin = v => {
          const s = v / 255;
          return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
        };
        return 0.2126 * toLin(r) + 0.7152 * toLin(g) + 0.0722 * toLin(b);
      };
      const contrastRatio = (c1, c2) => {
        const l1 = relLum(c1), l2 = relLum(c2);
        return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
      };
      const effectiveBg = el => {
        let cur = el;
        while (cur && cur.nodeType === 1) {
          const bg = parseRgb(getComputedStyle(cur).backgroundColor);
          if (bg && bg.a >= 0.99) return bg;
          cur = cur.parentElement;
        }
        return { r: 0, g: 0, b: 0, a: 1 };
      };

      if (getComputedStyle(document.documentElement).colorScheme !== 'dark') faults.push('color-scheme not dark');
      if ([...document.querySelectorAll('style')].some(s => /prefers-color-scheme\s*:\s*light/i.test(s.textContent))) faults.push('light media query found');

      const expectedSections = [
        'sec-topbar', 'sec-workboard', 'sec-charts', 'sec-diff', 'sec-d34',
        'sec-releases', 'sec-steps', 'sec-usage', 'sec-agents', 'sec-phone',
        'sec-browser', 'sec-files', 'sec-passwords', 'sec-system', 'sec-machine', 'sec-previews',
      ];
      for (const sid of expectedSections) {
        if (!document.getElementById(sid)) faults.push(`Missing section #${sid}`);
      }
      for (const sec of document.querySelectorAll('section.sec')) {
        if (!sec.querySelector('.sample-tag')) faults.push(`Section ${sec.id} missing Sample data label`);
      }

      const identityRgbs = new Set([
        'rgb(217, 119, 87)', 'rgb(255, 255, 255)', 'rgb(49, 134, 255)',
        'rgb(38, 165, 228)', 'rgb(163, 113, 247)',
        'rgb(7, 193, 96)', 'rgb(233, 79, 32)', 'rgb(255, 106, 0)',
        'rgb(47, 208, 192)', 'rgb(61, 139, 255)', 'rgb(255, 45, 120)', 'rgb(63, 207, 133)',
        'rgb(212, 122, 232)', 'rgb(155, 125, 245)', 'rgb(76, 201, 240)', 'rgb(183, 148, 246)',
      ]);
      const AMBER_RGB = 'rgb(229, 192, 123)';
      const COLORED_BORDERS = new Set([
        'rgb(229, 192, 123)', 'rgb(130, 217, 160)', 'rgb(130, 180, 255)', 'rgb(229, 57, 53)', 'rgb(38, 165, 228)',
      ]);
      const hasColoredBorder = el => {
        const cs = getComputedStyle(el);
        const sides = [
          [parseFloat(cs.borderTopWidth), cs.borderTopColor],
          [parseFloat(cs.borderRightWidth), cs.borderRightColor],
          [parseFloat(cs.borderBottomWidth), cs.borderBottomColor],
          [parseFloat(cs.borderLeftWidth), cs.borderLeftColor],
        ];
        return sides.some(([w, c]) => w > 0.5 && COLORED_BORDERS.has(c));
      };
      const hasAmberBorder = el => {
        const cs = getComputedStyle(el);
        const sides = [
          [parseFloat(cs.borderTopWidth), cs.borderTopColor],
          [parseFloat(cs.borderRightWidth), cs.borderRightColor],
          [parseFloat(cs.borderBottomWidth), cs.borderBottomColor],
          [parseFloat(cs.borderLeftWidth), cs.borderLeftColor],
        ];
        return sides.some(([w, c]) => w > 0.5 && c === AMBER_RGB);
      };

      let buttonsCheckedD19 = 0, hitAreas44D29 = 0, amberBordersD32 = 0, nestedBordersD32 = 0, identityLeaks = 0;
      let d34BrandButtonsChecked = 0, d34MinContrast = 99, d52TelegramButtons = 0;
      let d35ChartsChecked = 0, d45AlignedRowsChecked = 0;
      const vps = [...document.querySelectorAll('.vp')];

      for (const vp of vps) {
        const frameEl = vp.closest('[data-frame]');
        const fid = frameEl?.dataset.frame || 'unknown';
        const isBefore = frameEl?.dataset.d32Before === 'true';
        const is411 = vp.classList.contains('w-411');
        const is750 = vp.classList.contains('w-750');
        // v3.0: every touch width (390, 411, 750, 768, 1024) gets the 44 px rule, not only the two Fold widths
        const isTouchVp = is411 || is750 || vp.hasAttribute('data-touch');
        if (vp.scrollWidth > vp.clientWidth + 1) faults.push(`${fid}: vp overflow ${vp.scrollWidth} > ${vp.clientWidth}`);

        if (is411) {
          const vrw = vp.querySelector('.ver-row');
          if (vrw) {
            if (/\+3/.test(vrw.innerText)) faults.push(`${fid}: D29 violation — "+3" text still in .ver-row`);
            const vbtn = vrw.querySelector('.ver-chip-btn');
            if (vbtn && vbtn.getBoundingClientRect().height > 26) faults.push(`${fid}: D29 version trigger too tall`);
          }
        }

        if (isBefore) continue;

        // D46: never show old "i working"
        if (/\bi\s+working\b/i.test(vp.innerText)) faults.push(`${fid}: D46 violation — old "i working" found (must use ◐ working)`);

        // D22 identity scoping + D32 amber/nested border + D34 brand fill contrast
        for (const el of vp.querySelectorAll('*')) {
          if (!visible(el) || el.closest('svg')) continue;
          const cs = getComputedStyle(el);
          const idScope = el.closest('[data-identity]');
          if (!idScope) {
            if (identityRgbs.has(cs.backgroundColor) || identityRgbs.has(cs.color) || identityRgbs.has(cs.borderTopColor)) {
              identityLeaks++;
              faults.push(`${fid}: D22 identity colour leaked outside [data-identity] on <${el.tagName}.${el.className}>`);
            }
            if (hasAmberBorder(el)) {
              amberBordersD32++;
              faults.push(`${fid}: D32 violation — amber border found on <${el.tagName}.${el.className}>`);
            }
            if (hasColoredBorder(el) && !el.matches('button, input, .utb, .fbar-seg, .gauge-fill, .tmap-blk') && !el.closest('.fold-793')) {
              let p = el.parentElement;
              while (p && p !== vp) {
                if (hasColoredBorder(p) && !p.matches('.vp, .utb')) {
                  nestedBordersD32++;
                  faults.push(`${fid}: D32 violation — nested coloured border <${el.tagName}.${el.className}> inside <${p.tagName}.${p.className}>`);
                  break;
                }
                p = p.parentElement;
              }
            }
          } else if (el.matches('.brand-btn, .brand-chip')) {
            const fg = parseRgb(cs.color);
            const bg = effectiveBg(el);
            // D52 (j3w1, Thu 3 Dec): the one recorded exception to AA. Exactly white, bold, on Telegram blue, on the Telegram
            // brand button. Any other pair below 4.5 still fails, and so does this button with any other colour or weight.
            const d52 = el.matches('.brand-btn[data-identity="telegram"]') && cs.color === 'rgb(255, 255, 255)' && cs.backgroundColor === 'rgb(38, 165, 228)' && +cs.fontWeight >= 700;
            if (d52) d52TelegramButtons++;
            else if (fg && bg) {
              const ratio = contrastRatio(fg, bg);
              d34BrandButtonsChecked++;
              if (ratio < d34MinContrast) d34MinContrast = +ratio.toFixed(2);
              if (ratio < 4.5) faults.push(`${fid}: D34 WCAG FAIL on "${(el.innerText || '').trim()}" (${ratio.toFixed(2)}:1 < 4.5:1)`);
            }
          }
        }

        // D32: at most ONE amber text/fill element per [data-d32-group]
        for (const grp of vp.querySelectorAll('[data-d32-group]')) {
          let amberInGroup = 0;
          for (const el of grp.querySelectorAll('*')) {
            if (!visible(el)) continue;
            const cs = getComputedStyle(el);
            if (cs.color === AMBER_RGB || cs.backgroundColor === 'rgb(31, 26, 12)' || cs.backgroundColor === AMBER_RGB) amberInGroup++;
          }
          if (amberInGroup > 1) faults.push(`${fid}/${grp.dataset.d32Group}: D32 violation — ${amberInGroup} amber elements in group (max 1)`);
        }

        // D19 button hugging + D29 44px hit-area check
        for (const btn of vp.querySelectorAll('button')) {
          if (!visible(btn) || btn.closest('.tmap')) continue;
          const r = btn.getBoundingClientRect();
          if (!(btn.getAttribute('aria-label') || btn.innerText || '').trim()) faults.push(`${fid}: unnamed button`);
          if (isTouchVp) {
            // v3.2 (I11, D80): a control may be drawn under 44 px on touch; what must be 44 px is the area that takes the tap.
            // That area is the control's own ::after (the kit's hit pattern), measured where it really is: an ancestor that clips cuts it.
            const hitH = (el => { const r = el.getBoundingClientRect(), a = getComputedStyle(el, '::after'); let h = r.height; const ah = a.content !== 'none' && a.position === 'absolute' && a.pointerEvents !== 'none' ? parseFloat(a.height) || 0 : 0; if (ah > h) { let top = r.top - (ah - h) / 2, bot = r.bottom + (ah - h) / 2; for (let q = el.parentElement; q && !q.matches('.vp'); q = q.parentElement) { const c = getComputedStyle(q); if (/hidden|clip/.test(c.overflowY)) { const qr = q.getBoundingClientRect(); top = Math.max(top, qr.top); bot = Math.min(bot, qr.bottom); } } h = Math.max(h, bot - top); } return h; })(btn);
            if (hitH > r.height + 0.5) hitAreas44D29++;
            if (!btn.closest('.br-drawer, .data-row') && hitH < 43.5) {
              faults.push(`${fid}: Fold touch hit height ${hitH.toFixed(1)}px < 44px on "${(btn.innerText || btn.getAttribute('aria-label')).trim()}"`);
            }
          }
          if (btn.closest('.ph-dock') || btn.matches('.utb-ctl-dd, .ver-chip-btn, [role="combobox"], [role="option"]')) continue;
          // v3.2 (G1): a list row is a whole row by design ("the whole row is one button or link"), not a button that was stretched;
          // its width and states are checked by the G1 rules
          if (btn.matches('.lrow')) continue;
          const cs = getComputedStyle(btn);
          const gap = parseFloat(cs.columnGap) || parseFloat(cs.gap) || 0;
          let contentW = 0, visCount = 0;
          for (const node of btn.childNodes) {
            if (node.nodeType === 3) {
              const t = node.textContent.trim();
              if (!t) continue;
              const rng = document.createRange(); rng.selectNodeContents(node);
              const nr = rng.getBoundingClientRect();
              if (nr.width > 0.5) { contentW += nr.width; visCount++; }
            } else if (node.nodeType === 1) {
              const er = node.getBoundingClientRect();
              if (er.width > 0.5 && er.height > 0.5) { contentW += er.width; visCount++; }
            }
          }
          if (visCount > 1) contentW += gap * (visCount - 1);
          const isMin = (isTouchVp && r.width <= 45) || (!isTouchVp && r.width <= 37);
          if (!isMin) {
            buttonsCheckedD19++;
            if (r.width - contentW > 25.5) faults.push(`${fid}: D19 oversized button "${(btn.innerText || btn.getAttribute('aria-label')).trim()}" (${r.width.toFixed(1)}px vs ${contentW.toFixed(1)}px)`);
          }
        }

        // D45: Cards in a horizontal row must share baseline (±2px) on main buttons AND <= 40px empty below button!
        for (const grid of vp.querySelectorAll('.wait-band-h, .prev-grid')) {
          const cards = [...grid.children].filter(visible);
          if (cards.length < 2) continue;
          // Group cards sitting on the same horizontal row (same top ±8px)
          const rows = [];
          for (const c of cards) {
            const top = c.getBoundingClientRect().top;
            let row = rows.find(r => Math.abs(r.top - top) < 8);
            if (!row) { row = { top, cards: [] }; rows.push(row); }
            row.cards.push(c);
          }
          for (const row of rows) {
            if (row.cards.length < 2) continue;
            const mainBtns = row.cards.map(c => c.querySelector(':scope > .brand-btn, :scope > .wait-act, :scope > .card-open-btn')).filter(Boolean);
            if (mainBtns.length >= 2) {
              d45AlignedRowsChecked++;
              const bottoms = mainBtns.map(b => b.getBoundingClientRect().bottom);
              if (Math.max(...bottoms) - Math.min(...bottoms) > 2.5) {
                faults.push(`${fid}: D45 violation — main buttons in horizontal row misaligned by ${(Math.max(...bottoms) - Math.min(...bottoms)).toFixed(1)}px (> 2px)`);
              }
              for (const b of mainBtns) {
                const card = b.parentElement;
                const padB = parseFloat(getComputedStyle(card).paddingBottom) || 0;
                const emptyUnder = card.getBoundingClientRect().bottom - b.getBoundingClientRect().bottom - padB;
                if (emptyUnder > 40) faults.push(`${fid}: D45 violation — ${emptyUnder.toFixed(1)}px empty space under main button (> 40px)`);
              }
            }
          }
        }

        // D35 Bigger Charts check
        for (const ch of vp.querySelectorAll('[data-fluid-chart]')) {
          if (!visible(ch)) continue;
          const plot = ch.querySelector('.fchart-plot');
          if (!plot || !visible(plot)) continue;
          const panelBody = ch.closest('.panel-body') || ch.parentElement;
          const pbCs = getComputedStyle(panelBody);
          const innerW = panelBody.getBoundingClientRect().width - (parseFloat(pbCs.paddingLeft) || 0) - (parseFloat(pbCs.paddingRight) || 0);
          const pr = plot.getBoundingClientRect();
          const minRequiredH = Math.max(160, Math.min(320, innerW * 0.25));
          d35ChartsChecked++;
          if (pr.width < innerW * 0.90 - 1) faults.push(`${fid}: D35 blank side space (${pr.width.toFixed(1)} < 90% of ${innerW.toFixed(1)})`);
          if (pr.height < minRequiredH - 1) faults.push(`${fid}: D35 plot too short (${pr.height.toFixed(1)} < ${minRequiredH.toFixed(1)})`);
        }
      }

      // D35 Neighbour-height growth verification
      const pShort = document.querySelector('[data-frame="3.1440-half-short"] .fchart-plot');
      const pTall = document.querySelector('[data-frame="3.1440-half-tall"] .fchart-plot');
      if (!pShort || !pTall || pTall.getBoundingClientRect().height <= pShort.getBoundingClientRect().height + 20) {
        faults.push('D35 violation: chart beside tall neighbour did not grow');
      }

      // D12 empty-gap check (<= 120px) on side-by-side pairs
      for (const pair of document.querySelectorAll('[data-check-pair]')) {
        const vp = pair.closest('.vp');
        if (!vp || vp.classList.contains('w-411')) continue;
        const fid = pair.closest('[data-frame]')?.dataset.frame || 'unknown';
        const cols = [...pair.children].filter(visible);
        if (cols.length < 2) continue;
        // v3.2.3: the rule is for side-by-side pairs (its title); a pair the frame's width stacks (one column, below 900 px) has no gap beside it
        { const t0 = cols[0].getBoundingClientRect().top; if (!cols.slice(1).some(c => Math.abs(c.getBoundingClientRect().top - t0) < 1)) continue; }
        const hs = cols.map(c => c.getBoundingClientRect().height);
        if (Math.max(...hs) - Math.min(...hs) > 120) faults.push(`${fid}/${pair.dataset.checkPair}: pair height mismatch > 120px (${hs.map(Math.round).join(' vs ')})`);
      }

      // D30 + D36 Chart checks: solid #f73f35 + #ffa2a7, zero #000000 / transparent fills, value on every bar
      let d36SegmentsChecked = 0, d36BarValuesVisible = 0;
      for (const seg of document.querySelectorAll('.fbar-seg, .ch-sw, .gauge-fill, .mem-bar-fill, .funnel-bar > div, .tl-seg')) {
        if (!visible(seg)) continue;
        const bg = getComputedStyle(seg).backgroundColor;
        d36SegmentsChecked++;
        if (bg === 'rgb(0, 0, 0)' || bg === 'rgba(0, 0, 0, 0)' || bg === 'transparent') {
          faults.push(`D36 violation: chart segment <${seg.tagName}.${seg.className}> has forbidden fill "${bg}"`);
        }
      }
      for (const seg of document.querySelectorAll('.fbar-seg.s2, .gauge-fill.cache')) {
        const cs = getComputedStyle(seg);
        if (cs.backgroundColor !== 'rgb(255, 162, 167)') faults.push(`D36 violation: series-2/cache fill is ${cs.backgroundColor}, expected rgb(255, 162, 167)`);
        if (parseFloat(cs.borderTopWidth) > 0.5) faults.push('D36 violation: series-2/cache must be solid without outline');
      }
      for (const val of document.querySelectorAll('[data-fluid-chart] .fbar-val')) {
        const cs = getComputedStyle(val);
        if (cs.visibility === 'hidden' || cs.display === 'none' || !val.textContent.trim()) faults.push('D36 violation: hidden/empty bar value');
        else d36BarValuesVisible++;
      }

      // Item 28 Fix 1: Network Map zero #e53935, #f07178 + ✕ offline
      for (const svg of document.querySelectorAll('#sec-system svg.topo-svg')) {
        if (/#e53935/i.test(svg.outerHTML)) faults.push('Item 28 violation: #e53935 in Network Map SVG');
      }

      // Item 28 + D28 Machine Care checks
      const machTxt = [...document.querySelectorAll('#sec-machine .vp, #sec-system .vp')].map(v => v.innerText).join(' ');
      if (/\bswap\b/i.test(machTxt)) faults.push('D28 violation: "swap" found');
      const calmMachTxt = document.querySelector('[data-frame="14.M-calm-1440"]')?.innerText || '';
      if (!calmMachTxt.includes('45% · 43 GiB free') || !calmMachTxt.includes('46% · 329 GiB free') || !calmMachTxt.includes('5% · 973 MiB free')) {
        faults.push('Item 28 violation: Calm disks do not match today real use');
      }
      for (const cpuCard of document.querySelectorAll('[data-psi="cpu"]')) {
        if (cpuCard.querySelector('.t-warn, .t-danger') || /\b(warn|struggling)\b/i.test(cpuCard.innerText)) faults.push('Item 28 violation: CPU PSI must be info only');
      }

      // D39: No Agent fleet; full-row Shipped + table on Workboard
      if (document.querySelector('.vp .fleet-grid') || [...document.querySelectorAll('.vp')].some(v => /agent fleet/i.test(v.innerText))) faults.push('D39 violation: Agent fleet still present');
      const wbShipPlot = document.querySelector('[data-frame="2.1"] [data-fluid-chart="shipped14d"] .fchart-plot');
      if (!wbShipPlot || wbShipPlot.getBoundingClientRect().width < 1300) faults.push('D39 violation: Workboard Shipped chart not full-row');

      // D40: Sleeping & Releases 0/3/12 frames
      if (!document.querySelector('[data-frame="2.SR-1440"]') || !document.querySelector('[data-frame="2.SR-411"]')) faults.push('D40 violation: missing 2.SR frames');

      // D41: Idea B chosen only
      const vOpts = document.querySelector('[data-frame="2.V-opts"]')?.innerText || '';
      if (!/chosen \(D41\)/i.test(vOpts) || /Idea A|Idea C/i.test(vOpts)) faults.push('D41 violation: 2.V-opts must show Idea B only');
      for (const vr of document.querySelectorAll('.vp.w-411 .ver-row')) {
        if (!vr.querySelector('.ver-chip.warn .ver-chip-btn')) faults.push('D41 violation: 411 version trigger not Idea B');
      }

      // D42: Zero native <select>, open themed combobox listbox in 6.2
      if (document.querySelector('select')) faults.push('D42 violation: native <select> found');
      const openLb = document.querySelector('[data-frame="6.2"] [data-t-sel-list]:not([hidden])');
      if (!openLb || openLb.querySelectorAll('[role="option"]').length < 2) faults.push('D42 violation: 6.2 missing open themed select combobox');

      // D43: Read, don't operate — zero helper, zero cmd-box in Previews / Machine Care / System
      if (document.querySelector('#sec-previews .cmd-box, #sec-machine .cmd-box, #sec-system .cmd-box')) {
        faults.push('D43 violation: CLI Copy box found in Previews, Machine Care, or System');
      }
      if (!/No previews running\. Ask an agent to start one\./.test(document.querySelector('[data-frame="15.0-1440"]')?.innerText || '')) {
        faults.push('D43 violation: 15.0-1440 missing friendly empty sentence');
      }

      // D44: Locked choices — rejected options removed, System = 6th tab, merged purple #a371f7 on icon+word only
      for (const removed of ['1.B', '1.C', '1.D7', '14.B-411', '14.C-411', '14.BC-1440', '4.M-opts']) {
        if (document.querySelector(`[data-frame="${removed}"]`)) faults.push(`D44 violation: rejected option frame ${removed} still present`);
      }
      const tabs = [...document.querySelectorAll('[data-frame="2.1"] .sub-bar.d10-tabs .sub-tab')].map(t => t.innerText.trim());
      if (!/^System/i.test(tabs[5] || '')) faults.push(`D44 violation: System is not 6th tab (got "${tabs[5]}")`);
      const mergedEl = document.querySelector('[data-frame="4.M-final"] .git-sym.is-merged');
      if (!mergedEl || getComputedStyle(mergedEl).color !== 'rgb(163, 113, 247)') faults.push('D44 violation: merged mark not #a371f7 purple');

      // D46: ◐ working & i in review + full 6-mark Agent Map legend
      const amLegTxt = document.querySelector('[data-frame="9.2-live"] .am-legend')?.innerText || '';
      for (const mk of ['working', 'in review', 'finished', 'failed', 'waiting on j3w1', 'idle', 'queued']) {
        if (!amLegTxt.includes(mk)) faults.push(`D46 violation: Agent Map legend missing "${mk}"`);
      }
      // v3.1.1 (C26): a glyph is a shape named by its class, no longer a character
      for (const g of ['working', 'review', 'ok', 'danger', 'warn', 'neutral', 'queued']) if (!document.querySelector(`[data-frame="9.2-live"] .am-legend .sg.g-${g}`)) faults.push(`D46 violation: Agent Map legend missing the ${g} glyph`);
      // v3.2.4: the Previews "starting" health pill is gone (PES-V R1: nothing reads preview health); rule 3.2.4-P checks no health word is left

      // j3w1/theme b2b76be6 Scrollbar component check
      const sbThumb = getComputedStyle(document.documentElement).getPropertyValue('--sb-thumb').trim().toLowerCase();
      const sbTrack = getComputedStyle(document.documentElement).getPropertyValue('--sb-track').trim().toLowerCase();
      const sbHover = getComputedStyle(document.documentElement).getPropertyValue('--sb-thumb-hover').trim().toLowerCase();
      if (sbThumb !== '#c81a1a' || sbTrack !== '#000000' || sbHover !== '#9e231f') {
        faults.push(`Scrollbar b2b76be6 token mismatch: track=${sbTrack}, thumb=${sbThumb}, hover=${sbHover}`);
      }
      for (const sc of document.querySelectorAll('.t-scroll')) {
        if (sc.getAttribute('tabindex') !== '0' || sc.getAttribute('role') !== 'region') {
          faults.push(`Scrollbar b2b76be6 violation: .t-scroll missing tabindex="0" role="region"`);
        }
      }

      // D47: Typed step parts (instruction / command / prompt + manual typed word DRAINED) at 411 and 1440
      // v3.2.3 (the lead's ruling): the typed word is an instruction part of its own, { kind: 'instruction', text: 'Then type DRAINED' },
      // right after the apply command. Same strength: it says DRAINED, has no button, is never pre-filled (no field), never sent.
      for (const fid of ['7.4-411', '7.4-1440']) {
        const f = document.querySelector(`[data-frame="${fid}"]`);
        if (!f) { faults.push(`D47 violation: missing frame ${fid}`); continue; }
        // v3.1 (A4 correction): the sample step is an Orca update now, and its address says so
        if (f.dataset.url !== '/steps/750-orca-update') faults.push(`D47/D48 violation: ${fid} data-url="${f.dataset.url}" != /steps/750-orca-update`);
        const insts = [...f.querySelectorAll('[data-part="instruction"]')];
        const pInst = insts.find(p => !p.querySelector('.typed-w'));
        const cmds = [...f.querySelectorAll('[data-part="command"]')], pCmd = cmds.find(c => /\bapply\b/.test(c.innerText)) || cmds[0];
        const pPr = f.querySelector('[data-part="prompt"]');
        const typed = insts.filter(p => p.querySelector('.typed-w') && p.innerText.includes('DRAINED')), tw = typed[0];
        if (!pInst || !pCmd || !pPr || !tw) {
          faults.push(`D47 violation: ${fid} missing one of instruction/command/prompt/typed-word instruction`);
          continue;
        }
        if (typed.length !== 1) faults.push(`D47 violation: ${fid} ${typed.length} instruction parts carry the typed word; one does`);
        if (pInst.querySelector('button')) faults.push(`D47 violation: ${fid} instruction part must not have a Copy button`);
        if (tw.querySelector('button, [role="button"], a')) faults.push(`D47 violation: ${fid} typed word DRAINED must never have a button`);
        if (tw.querySelector('input, textarea, [contenteditable]')) faults.push(`D47 violation: ${fid} typed word DRAINED must never be pre-filled (no field in its part)`);
        if (tw.querySelector('.typed-w').textContent.trim() !== 'DRAINED') faults.push(`D47 violation: ${fid} the typed word part does not say DRAINED`);
        if (tw.dataset.part !== 'instruction' || tw.closest('[data-part="command"]')) faults.push(`D47 violation: ${fid} the typed word is not an instruction part of its own`);
        if (tw.previousElementSibling !== pCmd) faults.push(`D47 violation: ${fid} the typed word part does not follow the apply command`);
        if (f.querySelector('[data-part="command"] .typed-word-callout, [data-part="command"] .typed-w')) faults.push(`D47 violation: ${fid} a command part still carries the typed word`);
        if (!pCmd.querySelector('button') || ![...pCmd.querySelectorAll('button')].some(b => b.innerText.includes('Copy command'))) faults.push(`D47 violation: ${fid} the apply command lost "Copy command"`);
        if (!pCmd.innerText.includes('on dev, in your SSH terminal') || !pCmd.innerText.includes('Copy command')) {
          faults.push(`D47 violation: ${fid} command part missing where line or "Copy command"`);
        }
        if (!pPr.innerText.includes('Director') || !pPr.innerText.includes('Copy prompt · for the Director')) {
          faults.push(`D47 violation: ${fid} prompt part missing target agent or "Copy prompt · for the Director"`);
        }
        const cmdCode = pCmd.querySelector('.part-cmd-code');
        const prProse = pPr.querySelector('.part-prompt-prose');
        if (!cmdCode || !prProse) {
          faults.push(`D47 violation: ${fid} missing .part-cmd-code or .part-prompt-prose`);
        } else {
          const cmdFont = getComputedStyle(cmdCode).fontFamily.toLowerCase();
          const prFont = getComputedStyle(prProse).fontFamily.toLowerCase();
          if (!/mono|jetbrains|fira|consolas/.test(cmdFont)) faults.push(`D47 violation: ${fid} command code is not monospace (${cmdFont})`);
          if (/mono|jetbrains|fira|consolas/.test(prFont)) faults.push(`D47 violation: ${fid} prompt prose must be proportional, not monospace (${prFont})`);
        }
      }

      // D48: Shareable URL on EVERY frame caption + "showing 16:18 · updating" keep-old-data state
      let d48UrlsVerified = 0;
      for (const f of document.querySelectorAll('[data-frame]')) {
        const fid = f.dataset.frame;
        const url = (f.dataset.url || '').trim();
        const capUrl = f.querySelector(':scope > figcaption .furl');
        // v3.2 (F): two frames draw a Telegram message, which is not a page of the site and so has no address of its own. They are
        // named here, hold the drawing and no top bar, and their one link carries the D48 address it opens.
        if (f.hasAttribute('data-not-site')) {
          const open = f.querySelector('[data-telegram] [data-tg-open]');
          if (!['T.card', 'T.post'].includes(fid)) faults.push(`D48 violation: frame ${fid} is marked data-not-site but is not one of the two Telegram drawings`);
          else if (!f.querySelector('[data-telegram]') || f.querySelector('.utb, .tabs')) faults.push(`F violation: frame ${fid} must hold the Telegram drawing and no site chrome`);
          else if (!open || !open.dataset.tgOpen.startsWith('/') || open.getAttribute('href') !== '#' + open.dataset.tgOpen) faults.push(`F violation: frame ${fid} has no "Open on dev" link with a D48 address`);
          else d48UrlsVerified++;
          continue;
        }
        if (!url || !url.startsWith('/')) {
          faults.push(`D48 violation: frame ${fid} missing valid data-url ("${url}")`);
        } else if (!capUrl || capUrl.textContent.trim() !== url) {
          faults.push(`D48 violation: frame ${fid} caption missing matching .furl for "${url}"`);
        } else {
          d48UrlsVerified++;
        }
      }
      for (const fid of ['1.live-states', '3.states']) {
        const f = document.querySelector(`[data-frame="${fid}"]`);
        if (!f || !f.innerText.includes('showing 16:18 · updating')) {
          faults.push(`D48 violation: ${fid} missing "showing 16:18 · updating" keep-old-data state`);
        }
      }
      if (!document.querySelector('[data-frame="1.live-states"] [aria-busy="true"]')) {
        faults.push('D48 violation: 1.live-states updating state missing aria-busy="true" keeping old data visible');
      }

      // D23 Agent Map v11.2 comets
      let agentMapLiveComets = 0;
      for (const am of document.querySelectorAll('#sec-agents .am-v11[data-am-live="1"]')) {
        agentMapLiveComets += am.querySelectorAll('svg.sig path.head').length;
      }
      if (agentMapLiveComets < 4) faults.push('D23 violation: Agent Map live comets missing');

      return {
        faults,
        frameCount: vps.length,
        sectionsPresent: document.querySelectorAll('section.sec').length,
        buttonsCheckedD19,
        hitAreas44D29,
        amberBordersD32,
        nestedBordersD32,
        identityLeaks,
        d34BrandButtonsChecked, d52TelegramButtons,
        d34MinContrast: d34MinContrast === 99 ? null : d34MinContrast,
        d35ChartsChecked,
        d36SegmentsChecked,
        d36BarValuesVisible,
        d45AlignedRowsChecked,
        d48UrlsVerified,
        agentMapLiveComets,
      };
    });

    assert.deepEqual(res.faults, [], `Layout violations at ${width}px:\n` + res.faults.join('\n'));
    summary.framesChecked = res.frameCount;
    summary.sectionsPresent = res.sectionsPresent;
    summary.buttonsCheckedD19 = res.buttonsCheckedD19;
    summary.hitAreas44VerifiedD29 = res.hitAreas44D29;
    summary.amberBordersAfterD32 = res.amberBordersD32;
    summary.nestedColoredBordersD32 = res.nestedBordersD32;
    summary.identityLeaksOutsideScopeD22 = res.identityLeaks;
    summary.d34BrandButtonsChecked = res.d34BrandButtonsChecked;
    summary.d52TelegramButtonsWhiteOnBlue = (summary.d52TelegramButtonsWhiteOnBlue || 0) + res.d52TelegramButtons;
    summary.d34MinContrast = res.d34MinContrast;
    summary.d35ChartsChecked = res.d35ChartsChecked;
    summary.d36SegmentsChecked = res.d36SegmentsChecked;
    summary.d36BarValuesVisible = res.d36BarValuesVisible;
    summary.d39FullRowChartPassed = true;
    summary.d40ListsPassed = true;
    summary.d41IdeaBPassed = true;
    summary.d42ThemeControlsPassed = true;
    summary.d43ReadFirstPassed = true;
    summary.d44LockedChoicesPassed = true;
    summary.d45AlignedRowsChecked = res.d45AlignedRowsChecked;
    summary.d46WorkingReviewMarksPassed = true;
    summary.d47TypedPartsPassed = true;
    summary.d48UrlsVerified = res.d48UrlsVerified;
    summary.d48UpdatingStatePassed = true;
    summary.scrollbarB2b76be6Passed = true;
    summary.item28ChecksPassed = true;
    summary.agentMapLiveComets = res.agentMapLiveComets;
    summary.viewports[width] = { outerFitScrollWidth: fitOverflow.scrollW, outerFitInnerWidth: fitOverflow.innerW, passed: true };
  }

  // Interactive test 1: D42 themed combobox select in Releases 6.2
  const rSel = page.locator('[data-frame="6.2"] [data-t-select]').first();
  await rSel.locator('[data-t-sel-opt="pod"]').click();
  assert.equal((await rSel.locator('[data-t-sel-val]').innerText()).trim(), 'pod', 'D42 themed combobox did not commit pod');
  await rSel.locator('[data-t-sel-trigger]').click();
  await rSel.locator('[data-t-sel-opt="All projects"]').click();
  await rSel.locator('[data-t-sel-trigger]').click();

  // Interactive test 2: D40 Show all 12 in-place scroll toggle in Workboard 2.1
  const sBtn = page.locator('[data-frame="2.1"] [data-sleep-toggle]').first();
  await sBtn.click();
  assert.equal(await page.locator('[data-frame="2.1"] [data-sleep-list] .data-row').count(), 12, 'D40 Show all 12 failed');
  await sBtn.click();
  assert.equal(await page.locator('[data-frame="2.1"] [data-sleep-list] .data-row').count(), 5, 'D40 Show top 5 failed');


  // ==========================================================================================
  // v3.0 additions. Nothing above is relaxed. These run in 1:1 at a 1600 px window on every
  // frame of the deck, then again on all fifteen pages at each of the nine viewports.
  //   V1  no horizontal overflow outside data tables (also overflow hidden by the frame clip)
  //   V2  no clipped text
  //   V3  no overlapping controls
  //   V4  44 px targets for every control on touch widths (links, summaries, inputs, map nodes)
  //   D49 one state, shown once (top bar; top bar against the first screen of the body)
  //   AM  Agent Map: fits its stage, no node overlap, no cut titles, every parent edge drawn and
  //       truthful, packets only for events, legend below, layout stable on state change
  // ==========================================================================================
  const VIEWPORTS_V3 = [[3440, 1440], [2560, 1440], [1920, 1080], [1440, 900], [1024, 768], [768, 1024], [390, 844], [411, 793], [750, 665]];
  const v3Check = async rootSel => page.evaluate(({ rootSel, VPH }) => {
    const faults = [], n = { frames: 0, elements: 0, texts: 0, controls: 0, touchTargets: 0, d49Bars: 0, d49Bodies: 0, d49BeforeCaught: 0, maps: 0, mapNodes: 0, mapEdges: 0 };
    const ovCache = new WeakMap();
    const ov = el => { let v = ovCache.get(el); if (!v) { const cs = getComputedStyle(el); v = { x: cs.overflowX, y: cs.overflowY }; ovCache.set(el, v); } return v; };
    // the part of a rect that survives every clipping ancestor below the frame
    const clip = (r, el, stop) => {
      let x1 = r.left, y1 = r.top, x2 = r.right, y2 = r.bottom, clipper = null, scroller = false;
      for (let p = el.parentElement; p && p !== stop; p = p.parentElement) {
        const o = ov(p); if (o.x === 'visible' && o.y === 'visible') continue;
        const pr = p.getBoundingClientRect(); let cut = false;
        if (o.x !== 'visible') { if (pr.left > x1 + 0.5 || pr.right < x2 - 0.5) cut = true; x1 = Math.max(x1, pr.left); x2 = Math.min(x2, pr.right); }
        if (o.y !== 'visible') { if (pr.top > y1 + 0.5 || pr.bottom < y2 - 0.5) cut = true; y1 = Math.max(y1, pr.top); y2 = Math.min(y2, pr.bottom); }
        if (cut && !clipper) { clipper = p; scroller = /auto|scroll/.test(o.x + o.y); }
      }
      return { x1, y1, x2, y2, w: Math.max(0, x2 - x1), h: Math.max(0, y2 - y1), clipper, scroller };
    };
    const shown = el => el.checkVisibility({ checkOpacity: false, checkVisibilityCSS: true }) && !(el.closest('details:not([open])') && !el.closest('summary'));
    const STATE = /\b(connecting|connected|reconnecting|disconnected|offline|live|updating|updated|stale|stopped|paused|working|waiting|failed|idle|starting|loading)\b/gi;
    const words = t => (t.match(STATE) || []).map(w => w.toLowerCase());
    // v3.2.3: the date picker's calendar is a popover over the page (C6), like the select's list; the v3.2.3 block checks it is drawn on top
    const OVERLAY = '.menu, .t-sel-list, .t-date-cal, .ver-pop, .dlg, .drw, .am-sheet, .tip, .kbd-mock, .scrim, .inbox';
    for (const frame of document.querySelectorAll(`${rootSel} [data-frame], ${rootSel}[data-frame]`)) {
      const vp = frame.querySelector('.vp'); if (!vp) continue;
      const fid = frame.dataset.frame, W = +vp.dataset.w, touch = vp.hasAttribute('data-touch'), vr = vp.getBoundingClientRect(); n.frames++;
      if (vp.scrollWidth > vp.clientWidth + 1) faults.push(`${fid}: V1 frame scrolls sideways (${vp.scrollWidth} > ${vp.clientWidth})`);
      if (Math.abs(vr.width - W) > 1) faults.push(`${fid}: frame is ${vr.width}px wide, expected ${W}`);
      // V1 + V2
      for (const el of vp.querySelectorAll('*')) {
        if (el instanceof SVGElement && el.tagName !== 'svg') continue;
        if (!shown(el) || el.closest('.fold-line')) continue;
        const r = el.getBoundingClientRect(); if (r.width < 0.5 || r.height < 0.5) continue;
        n.elements++;
        const o = ov(el);
        if (/auto|scroll/.test(o.x) && el.scrollWidth > el.clientWidth + 1 && !el.matches('.tbl-wrap, .chart-dt-wrap')) faults.push(`${fid}: V1 sideways scroll outside a data table on <${el.tagName.toLowerCase()} class="${el.className}">`);
        const c = clip(r, el, vp);
        if (c.w > 0.5 && c.h > 0.5 && (c.x2 > vr.right + 1 || c.x1 < vr.left - 1)) faults.push(`${fid}: V1 <${el.tagName.toLowerCase()} class="${(el.className.baseVal ?? el.className).slice(0, 40)}"> leaves the frame by ${Math.max(c.x2 - vr.right, vr.left - c.x1).toFixed(1)}px`);
        // text
        const tn = [...el.childNodes].filter(x => x.nodeType === 3 && x.textContent.trim());
        // not checked: screen-reader-only captions (.vh), and the approved v11.2 tree kept unchanged for the side-by-side,
        // which cuts titles with an ellipsis (one of the things the new map removes)
        if (!tn.length || el.closest('[aria-hidden="true"], .br-page, .kbd-mock, .vh, .am-v11')) continue;
        n.texts++;
        const label = `"${el.textContent.trim().slice(0, 28)}"`;
        const cs = getComputedStyle(el);
        if (cs.display !== 'inline' && !/auto|scroll/.test(o.x + o.y)) {
          if (o.x !== 'visible' && el.scrollWidth - el.clientWidth > 1.5) faults.push(`${fid}: V2 text cut sideways ${label} (${el.scrollWidth} > ${el.clientWidth})`);
          if (o.y !== 'visible' && el.scrollHeight - el.clientHeight > 5) faults.push(`${fid}: V2 text cut vertically ${label} (${el.scrollHeight} > ${el.clientHeight})`);
        }
        for (const t of tn) {
          const rng = document.createRange(); rng.selectNodeContents(t); const tr = rng.getBoundingClientRect(); if (tr.width < 0.5) continue;
          const tc = clip(tr, t.parentElement === el ? { parentElement: el } : el, vp);
          if (!tc.clipper || tc.scroller) continue;
          const lostX = tr.width - tc.w, lostY = tr.height - tc.h;
          if (lostX <= 2 && lostY <= 5) continue;
          // progressive disclosure in a map node: a whole fact that does not fit is left out, never cut in half
          if ((tc.w < 0.5 || tc.h < 0.5) && el.closest('.am3-n .r2, .am3-n .cx, .am3-n .hs')) continue;
          faults.push(`${fid}: V2 text clipped by <${tc.clipper.tagName.toLowerCase()} class="${tc.clipper.className}"> ${label} (lost ${lostX.toFixed(1)} × ${lostY.toFixed(1)})`);
        }
      }
      // V3 + V4
      const ctl = [...vp.querySelectorAll('button, a[href], input, summary, [role="switch"], [role="button"][tabindex]')].filter(shown).map(el => {
        const r = el.getBoundingClientRect(), c = clip(r, el, vp); return { el, r, c, layer: el.closest(OVERLAY) };
      }).filter(x => x.c.w > 1 && x.c.h > 1);
      n.controls += ctl.length;
      for (let i = 0; i < ctl.length; i++) for (let j = i + 1; j < ctl.length; j++) {
        const a = ctl[i], b = ctl[j];
        if (a.layer !== b.layer || a.el.contains(b.el) || b.el.contains(a.el)) continue;
        if (a.el.closest('label') && a.el.closest('label') === b.el.closest('label')) continue;
        // v3.2 (G3): the two handles of one two-handle range share one track by design; the G3 rules below check that they never cross
        if (a.el.closest('.rng2') && a.el.closest('.rng2') === b.el.closest('.rng2') && a.el.matches('input[type="range"]') && b.el.matches('input[type="range"]')) continue;
        const w = Math.min(a.c.x2, b.c.x2) - Math.max(a.c.x1, b.c.x1), h = Math.min(a.c.y2, b.c.y2) - Math.max(a.c.y1, b.c.y1);
        if (w > 1.5 && h > 1.5) faults.push(`${fid}: V3 controls overlap by ${w.toFixed(0)} × ${h.toFixed(0)}: "${(a.el.innerText || a.el.getAttribute('aria-label') || a.el.tagName).trim().slice(0, 24)}" and "${(b.el.innerText || b.el.getAttribute('aria-label') || b.el.tagName).trim().slice(0, 24)}"`);
      }
      if (touch) for (const { el, r } of ctl) {
        if (el.matches('button')) continue; // buttons are covered by the D29 check above
        if (el.closest('.br-drawer, .data-row, .kbd-mock') || el.matches('input[type="checkbox"], input[type="radio"]')) continue;
        if (el.matches('a') && getComputedStyle(el).display === 'inline') continue; // a link inside a sentence
        let hh = (el => { const r = el.getBoundingClientRect(), a = getComputedStyle(el, '::after'); let h = r.height; const ah = a.content !== 'none' && a.position === 'absolute' && a.pointerEvents !== 'none' ? parseFloat(a.height) || 0 : 0; if (ah > h) { let top = r.top - (ah - h) / 2, bot = r.bottom + (ah - h) / 2; for (let q = el.parentElement; q && !q.matches('.vp'); q = q.parentElement) { const c = getComputedStyle(q); if (/hidden|clip/.test(c.overflowY)) { const qr = q.getBoundingClientRect(); top = Math.max(top, qr.top); bot = Math.min(bot, qr.bottom); } } h = Math.max(h, bot - top); } return h; })(el);
        const lab = el.closest('label'); if (lab) hh = Math.max(hh, lab.getBoundingClientRect().height);
        n.touchTargets++;
        if (hh < 43.5) faults.push(`${fid}: V4 touch target ${hh.toFixed(1)}px < 44px on <${el.tagName.toLowerCase()} class="${el.className}"> "${(el.innerText || el.getAttribute('aria-label') || '').trim().slice(0, 24)}"`);
      }
      // D49: one state, shown once
      const before = frame.hasAttribute('data-d49-before'); let beforeHit = false;
      for (const bar of vp.querySelectorAll('.utb')) {
        const sub = bar.nextElementSibling && bar.nextElementSibling.matches('.sub-bar') ? bar.nextElementSibling : null;
        const ws = words(bar.innerText + ' ' + (sub ? sub.innerText : '')), dup = [...new Set(ws.filter((w, i) => ws.indexOf(w) !== i))];
        n.d49Bars++;
        if (dup.length) { if (before) beforeHit = true; else faults.push(`${fid}: D49 the top bar says "${dup.join('", "')}" twice`); }
        if (bar.parentElement.matches('.page') && bar.parentElement.parentElement === vp) {
          const H = VPH[W] || 900, set = new Set(ws); n.d49Bodies++;
          for (const st of vp.querySelectorAll('[role="status"], [role="alert"], [role="alertdialog"], [aria-live], .alert, .am3-sum, .ph-screen, [data-page-state]')) {
            if (st.closest('.utb, .sub-bar') || !shown(st)) continue;
            if (st.getBoundingClientRect().top - vr.top >= H) continue;
            const again = [...new Set(words(st.innerText))].filter(w => set.has(w));
            if (again.length) { if (before) beforeHit = true; else faults.push(`${fid}: D49 "${again.join('", "')}" is in the top bar and again in the body (${st.className || st.getAttribute('role')})`); }
          }
        }
      }
      if (before) { if (beforeHit) n.d49BeforeCaught++; else faults.push(`${fid}: D49 rule did not catch the "before" bar`); }
      // Agent Map
      for (const am of vp.querySelectorAll('.am3[data-am3]')) {
        n.maps++;
        const cfg = JSON.parse(am.dataset.am3), stage = am.querySelector('.am3-stage'), canvas = am.querySelector('.am3-canvas'), cr = canvas.getBoundingClientRect();
        if (canvas.offsetWidth > stage.clientWidth + 1) faults.push(`${fid}: AM canvas ${canvas.offsetWidth}px wider than its stage ${stage.clientWidth}px`);
        const nodes = [...am.querySelectorAll('.am3-n')].map(el => ({ el, id: el.dataset.id, r: el.getBoundingClientRect() }));
        n.mapNodes += nodes.length;
        if (!nodes.some(x => x.el.classList.contains('hub'))) faults.push(`${fid}: AM no Director hub`);
        for (let i = 0; i < nodes.length; i++) {
          const a = nodes[i];
          if (a.r.left < cr.left - 1 || a.r.right > cr.right + 1 || a.r.top < cr.top - 1 || a.r.bottom > cr.bottom + 1) faults.push(`${fid}: AM node ${a.id} outside the canvas`);
          if (touch && a.r.height < 43.5) faults.push(`${fid}: AM node ${a.id} is ${a.r.height.toFixed(0)}px tall on a touch width`);
          const g = a.el.querySelector('.g, .em');
          // v3.2 (H1): a role mark is a shape (.rm) for the eight marks the served face lacks, or one of the characters it holds
          if (!g || !(g.querySelector('.rm[data-rm]') || /^[◆△✓▪]$/.test(g.textContent.trim()))) faults.push(`${fid}: AM node ${a.id} has no role glyph`);
          // v3.2.3 item 11 (#797): unknown is a state of its own (state not reported / not recognised); rule 11 below checks its words and mark
          if (!/\bs-(working|review|finished|failed|you|idle|queued|unknown)\b/.test(a.el.className)) faults.push(`${fid}: AM node ${a.id} has no state`);
          // v3.1 (D58): a zone tile ("Analysts ▸ 6 folded") stands for a folded zone, not for one agent: it shows its folded count instead of a state
          if (a.el.classList.contains('is-more')) { n.mapZoneTiles = (n.mapZoneTiles || 0) + 1; if (!/^more:/.test(a.id) || a.el.dataset.fold !== 'closed' || !/\d+ folded/.test(a.el.querySelector('.fold')?.textContent || '')) faults.push(`${fid}: AM zone tile ${a.id} does not say how many agents it folds`); }
          else { const st = a.el.querySelector('.stw, .sm'); if (!st || !st.querySelector('.sg[class*="g-"]')) faults.push(`${fid}: AM node ${a.id} shows no state glyph`); if (/^more:/.test(a.id)) faults.push(`${fid}: AM zone tile ${a.id} is not marked as one`); }
          for (const t of a.el.querySelectorAll('.ct, .hn, .stw')) { const tr = t.getBoundingClientRect(); if (tr.right > a.r.right + 0.5 || tr.bottom > a.r.bottom + 0.5 || tr.top < a.r.top - 0.5 || t.scrollWidth > t.clientWidth + 1) faults.push(`${fid}: AM label cut on ${a.id} "${t.textContent.trim().slice(0, 24)}"`); }
          for (let j = i + 1; j < nodes.length; j++) { const b = nodes[j], w = Math.min(a.r.right, b.r.right) - Math.max(a.r.left, b.r.left), h = Math.min(a.r.bottom, b.r.bottom) - Math.max(a.r.top, b.r.top); if (w > 1 && h > 1) faults.push(`${fid}: AM nodes ${a.id} and ${b.id} overlap`); }
          if (a.el.classList.contains('hub')) continue;
          const par = a.el.dataset.parent, path = am.querySelector(`.am3-edges path[data-to="${a.id}"]`);
          if (!par) faults.push(`${fid}: AM node ${a.id} has no parent`);
          else if (!nodes.some(x => x.id === par)) faults.push(`${fid}: AM parent ${par} of ${a.id} is not drawn`);
          if (!path) faults.push(`${fid}: AM no edge into ${a.id}`);
          else { n.mapEdges++; if (path.dataset.from !== par) faults.push(`${fid}: AM edge into ${a.id} comes from ${path.dataset.from}, its parent is ${par} (#741 Agent Map parenting)`); if (!(path.getAttribute('d') || '').includes('L')) faults.push(`${fid}: AM edge into ${a.id} is empty`); }
        }
        if (am.querySelectorAll('.am3-edges path').length !== nodes.length - 1) faults.push(`${fid}: AM ${am.querySelectorAll('.am3-edges path').length} edges for ${nodes.length} nodes`);
        for (const rl of am.querySelectorAll('.am3-rl')) { const rr = rl.getBoundingClientRect(); if (rr.right > cr.right + 1) faults.push(`${fid}: AM zone label "${rl.textContent.trim().slice(0, 20)}" leaves the canvas`); }
        if (!frame.hasAttribute('data-lab-frame')) { const heads = am.querySelectorAll('.am3-sig .head').length, pillEls = [...am.querySelectorAll('.am3-pill')], pills = pillEls.length, want = (cfg.signals || []).length;
          // v3.1 (D58): an event whose two ends are inside one folded tile has no route to travel: it shows its pill on that tile and no packet
          const inside = pillEls.filter(p => p.classList.contains('is-inside'));
          for (const p of inside) { const host = nodes.find(x => x.id === p.dataset.to); if (p.dataset.from !== p.dataset.to || !host || host.el.dataset.fold !== 'closed') faults.push(`${fid}: AM pill "${p.getAttribute('aria-label')}" has no packet but its ends are not inside one folded tile`); }
          n.mapInsidePills = (n.mapInsidePills || 0) + inside.length;
          // v3.1.1 (C22 · D72): two packets in flight at most, in a still frame too; a further event is shown landed, by its pill alone
          const landed = pillEls.filter(p => p.dataset.landed === '1').length; n.c22FrozenLanded = (n.c22FrozenLanded || 0) + landed;
          if (heads > 2) faults.push(`${fid}: C22 a still frame shows ${heads} packets in flight (two at most)`);
          if (heads !== Math.min(2, want - inside.length) || heads + landed !== want - inside.length || pills !== want) faults.push(`${fid}: AM ${heads} packets, ${landed} landed and ${pills} pills for ${want} events (motion must stand for an event)`); }
        const legend = vp.querySelector('.am-legend'); if (!legend) faults.push(`${fid}: AM legend missing`); else {
          // v3.1.1 (C28 · D76): map → session log → legend, on every screen and fleet size. No side rail: the log's top edge follows the map's
          // bottom edge (or the open agent sheet's, on a phone), then the legend follows the log. Both are as wide as the map.
          const lr = legend.getBoundingClientRect(), ar = am.getBoundingClientRect(), log = vp.querySelector('.am-session-log'), sheet = vp.querySelector('[data-am-sheet] .drw');
          if (vp.querySelector('.am-main.is-rail') || am.dataset.rail) faults.push(`${fid}: C28 the side rail is back`);
          if (log) { const gr = log.getBoundingClientRect(), above = sheet ? sheet.getBoundingClientRect() : ar; n.c28Maps = (n.c28Maps || 0) + 1;
            if (gr.top < ar.bottom - 1) faults.push(`${fid}: C28 the session log is not below the map`);
            if (gr.top - above.bottom > 28 || gr.top < above.bottom - 1) faults.push(`${fid}: C28 the session log's top is ${(gr.top - above.bottom).toFixed(1)} px from the ${sheet ? "sheet's" : "map's"} bottom edge (it must follow it)`);
            if (lr.top < gr.bottom - 1 || lr.top - gr.bottom > 28) faults.push(`${fid}: C28 the legend does not follow the session log (${(lr.top - gr.bottom).toFixed(1)} px)`);
            /* the map bleeds to the screen's edges; the two panels keep the page's 12 px margin */ if (gr.left < ar.left - 1 || ar.width - gr.width > 32 || Math.abs(lr.width - gr.width) > 1.5 || Math.abs(lr.left - gr.left) > 1.5) faults.push(`${fid}: C28 the log and legend are not as wide as the map (${Math.round(ar.width)}, ${Math.round(gr.width)}, ${Math.round(lr.width)})`);
            const peek = am.dataset.logPeek; n.c28Peek = n.c28Peek || {}; n.c28Peek[peek] = (n.c28Peek[peek] || 0) + 1; if (!['shown', 'below'].includes(peek)) faults.push(`${fid}: C28 the map does not say whether the newest log row is on the first screen`);
            // "shown" must be true: the newest row's bottom edge is inside the first screen
            if (peek === 'shown' && !sheet && +vp.dataset.h) { const row = log.querySelector('.am-log-row'), vr2 = vp.getBoundingClientRect(); if (row && row.getBoundingClientRect().bottom > vr2.top + +vp.dataset.h + 1) faults.push(`${fid}: C28 the map says the newest log row shows, but it ends ${(row.getBoundingClientRect().bottom - vr2.top - +vp.dataset.h).toFixed(0)} px below the first screen`); } }
        }
        if (!vp.querySelector('.am-session-log')) faults.push(`${fid}: AM session log missing`);
        if (cfg.sel) { const sel = am.querySelector('.am3-n.is-sel'); if (!sel || sel.dataset.id !== cfg.sel) faults.push(`${fid}: AM selected agent not marked`); if (!am.classList.contains('has-focus') || am.querySelectorAll('.am3-n.is-rel').length < 2) faults.push(`${fid}: AM focus and context missing`); if (!vp.querySelector('[data-am-drawer]')) faults.push(`${fid}: AM agent detail missing`); else if (/stdout|\$ /.test(vp.querySelector('[data-am-drawer]').innerText)) faults.push(`${fid}: AM detail shows terminal output`); }
      }
    }
    return { faults, n };
  }, { rootSel, VPH: Object.fromEntries(VIEWPORTS_V3) });

  await page.setViewportSize({ width: 1600, height: 1000 });
  await page.locator('[data-scale="act"]').click();
  await page.waitForTimeout(150);
  const v3 = { deck: null, viewports: {} };
  const v3Faults = [];
  { const res = await v3Check('#app'); v3.deck = res.n; v3Faults.push(...res.faults); }
  for (const [vw, vh] of VIEWPORTS_V3) {
    await page.locator(`[data-vp-mode="${vw}"]`).click();
    await page.waitForTimeout(120);
    const count = await page.locator('#vp-matrix [data-frame]').count();
    // v3.2 (E): fifteen pages
    if (count !== 15) v3Faults.push(`viewport ${vw}: ${count} pages, expected 15`);
    const res = await v3Check('#vp-matrix');
    v3.viewports[`${vw}x${vh}`] = { ...res.n, faults: res.faults.length };
    v3Faults.push(...res.faults.map(f => `[${vw}×${vh}] ${f}`));
  }
  // required frames: nine viewports × three fleet sizes, the comparison, focus, signal, fold and D49
  const need = [...VIEWPORTS_V3.flatMap(([w]) => [6, 17, 40].map(k => `9.G.${w}.${k}`)), '9.C-1440-new', '9.C-1440-v11', '9.C-411-new', '9.C-411-v11', '9.2-live', '9.1-live', '9.lab', 'F.work.cover', 'F.work.inner', 'F.agents.cover', 'F.agents.inner', '13.kbd', '1.D49-before-1440', '1.D49-after-1440', '1.D49-before-411', '1.D49-after-411', 'K.1440', 'K.411', '5.roles'];
  for (const id of need) if (!(await page.locator(`[data-frame="${id}"]`).count())) v3Faults.push(`required frame ${id} missing`);
  // the map must change its composition with the space, not just shrink
  const tpls = await page.evaluate(() => Object.fromEntries([...document.querySelectorAll('[data-frame^="9.G."] .am3[data-am3]')].map(a => [a.closest('[data-frame]').dataset.frame, `${a.dataset.tpl}/${a.dataset.detailLevel}`])));
  if (new Set(Object.values(tpls).map(t => t.split('/')[0])).size < 3) v3Faults.push(`Agent Map used fewer than three layouts across the gallery: ${JSON.stringify(tpls)}`);
  v3.agentMapLayouts = tpls;
  // Agent Map lab: a state change or a signal moves nothing; a signal draws one packet and logs one row
  const lab = page.locator('[data-frame="9.lab"]');
  const snap = () => lab.evaluate(f => Object.fromEntries([...f.querySelectorAll('.am3-n')].map(e => [e.dataset.id, e.style.transform + e.style.width + e.style.height])));
  const p0 = await snap();
  await page.locator('[data-lab-act="state"]').click();
  await page.waitForTimeout(250);
  const p1 = await snap();
  assert.deepEqual(p1, p0, 'Agent Map moved nodes on a state change');
  const logRows0 = await lab.locator('.am-log-row').count();
  await page.locator('[data-lab-sig="dispatch"]').click();
  await page.waitForTimeout(160);
  assert((await lab.locator('.am3-sig .head').count()) === 1, 'Agent Map: a dispatch event did not draw exactly one packet');
  await page.waitForTimeout(3200);   // v3.1.1 (C22): a packet now takes 1200–2800 ms
  assert.deepEqual(await snap(), p0, 'Agent Map moved nodes on a signal');
  assert.equal(await lab.locator('.am-log-row').count(), logRows0 + 1, 'Agent Map: the signal was not written to the session log');
  // v3.1.1 (C22 · D72): never more than two packets in flight on one map. Three events at once: two travel, the third lands at once; all three are logged.
  { const rows1 = await lab.locator('.am-log-row').count(); for (let i = 0; i < 3; i++) await page.locator('[data-lab-sig="dispatch"]').click();
    await page.waitForTimeout(200); const flying = await lab.locator('.am3-sig .head').count();
    assert(flying <= 2 && flying >= 1, `Agent Map: ${flying} packets in flight after three events at once (two at most)`);
    await page.waitForTimeout(3400); const rows2 = await lab.locator('.am-log-row').count();
    assert(rows2 >= Math.min(rows1 + 3, 6), `Agent Map: three events at once wrote ${rows2 - rows1} log rows`); summary.c22MaxInFlight = flying; }
  assert((await lab.locator('.am3-pill').count()) >= 1, 'Agent Map: no pill says what moved');
  await page.locator('[data-lab-act="add"]').click();
  await page.waitForTimeout(250);
  const p2 = await snap();
  assert.equal(Object.keys(p2).length, Object.keys(p0).length + 1, 'Agent Map: added agent not drawn');
  await page.locator('[data-lab-act="remove"]').click();
  await page.waitForTimeout(250);
  assert.deepEqual(await snap(), p0, 'Agent Map did not return to the same layout after add then remove');
  await lab.locator('.am3-n[data-id="wk-750b"]').click();
  await page.waitForTimeout(250);
  assert.equal(await lab.getAttribute('data-url'), '/agents/wk-750b', 'D48: opening an agent did not give it its own URL');
  assert((await lab.locator('[data-am-drawer]').count()) === 1, 'Agent Map: opening an agent did not show its detail');
  await page.keyboard.press('Escape');
  await page.waitForTimeout(200);
  for (const [w, tpl] of [[411, 'stack'], [2560, 'spine'], [1440, 'crown']]) {
    await page.locator('[data-lab-width]').evaluate((el, w) => { el.value = w; el.dispatchEvent(new Event('input', { bubbles: true })); }, w);
    // v3.1: wait for the 180 ms node transition to end before measuring (250 ms was too close on the larger deck)
    await page.waitForTimeout(250);
    await lab.evaluate(f => Promise.all(f.getAnimations({ subtree: true }).filter(a => a.constructor.name === 'CSSTransition').map(a => a.finished.catch(() => {}))));
    assert.equal(await lab.locator('.am3[data-am3]').getAttribute('data-tpl'), tpl, `Agent Map at ${w}px should compose as ${tpl}`);
    const res = await v3Check('[data-frame="9.lab"]');
    v3Faults.push(...res.faults.map(f => `[lab ${w}] ${f}`));
  }
  // reduced motion: an event still lands (pill + log) but nothing travels
  { const rm = await browser.newPage({ viewport: { width: 1600, height: 1000 }, colorScheme: 'dark', reducedMotion: 'reduce' });
    await rm.goto(pathToFileURL(targetPath).href); await rm.evaluate(() => document.fonts.ready); await rm.waitForTimeout(250);
    await rm.locator('[data-lab-sig="pass"]').click(); await rm.waitForTimeout(120);
    const moving = await rm.evaluate(() => document.getAnimations().filter(a => a.playState === 'running').length);
    assert.equal(moving, 0, `reduced motion: ${moving} animations still running`);
    assert.equal(await rm.locator('[data-frame="9.lab"] .am3-sig .head').count(), 0, 'reduced motion: a packet still travels');
    assert((await rm.locator('[data-frame="9.lab"] .am3-pill').count()) >= 1, 'reduced motion: the event left no pill');
    await rm.close(); v3.reducedMotionPassed = true; }
  assert.deepEqual(v3Faults, [], `v3.0 violations (${v3Faults.length}):\n${v3Faults.slice(0, 120).join('\n')}`);
  summary.v3 = v3;

  // ==========================================================================
  // v3.1 rules (DESIGNER-SPEC-3.1.md A1–A6, C1–C18). Added to the rules above; none of those is relaxed.
  // ==========================================================================
  const v31 = {}, v31Faults = [];
  await page.locator('[data-lab-width]').evaluate(el => { el.value = 1440; el.dispatchEvent(new Event('input', { bubbles: true })); });
  await page.waitForTimeout(200);
  const r31 = await page.evaluate(() => {
    const faults = [], n = {}, bump = (k, by = 1) => { n[k] = (n[k] || 0) + by; };
    const vis = el => { if (!el || el.closest('[hidden]')) return false; const r = el.getBoundingClientRect(), cs = getComputedStyle(el); return r.width > 0.5 && r.height > 0.5 && cs.visibility !== 'hidden' && cs.display !== 'none'; };
    const fidOf = el => el.closest('[data-frame]')?.dataset.frame || 'unknown';
    const hex = v => { const m = String(v).trim().match(/^rgba?\((\d+), (\d+), (\d+)/); return m ? '#' + [1, 2, 3].map(i => (+m[i]).toString(16).padStart(2, '0')).join('') : String(v).trim().toLowerCase(); };
    // A1 · touch size follows the device, not the width
    const TOUCH_W = new Set([390, 411, 750, 768]);
    for (const vp of document.querySelectorAll('.vp')) {
      const fid = fidOf(vp), w = +vp.dataset.w, ptr = vp.dataset.pointer; bump('a1Frames');
      if (ptr !== 'touch' && ptr !== 'mouse') { faults.push(`${fid}: A1 frame has no pointer (touch or mouse)`); continue; }
      if (vp.hasAttribute('data-touch') !== (ptr === 'touch')) faults.push(`${fid}: A1 pointer is ${ptr} but the touch sizing is ${vp.hasAttribute('data-touch') ? 'on' : 'off'}`);
      if (fid === 'P.1024-touch' || fid === '9.lab') continue;
      if ((ptr === 'touch') !== TOUCH_W.has(w)) faults.push(`${fid}: A1 a ${w}px frame is drawn for ${ptr}`);
    }
    { const m = document.querySelector('[data-frame="P.1024-mouse"] .vp'), t = document.querySelector('[data-frame="P.1024-touch"] .vp');
      if (!m || !t) faults.push('A1 the 1024 mouse / touch pair is missing');
      else { if (m.dataset.pointer !== 'mouse' || t.dataset.pointer !== 'touch' || +m.dataset.w !== 1024 || +t.dataset.w !== 1024) faults.push('A1 the 1024 pair is not one mouse and one touch frame at 1024');
        const hs = vp => [...vp.querySelectorAll('button, a.btn, [role="tab"], [role="radio"], [role="switch"]')].filter(vis).map(b => { const r = b.getBoundingClientRect(), a = getComputedStyle(b, '::after'); let h = r.height; if (a.content !== 'none' && a.position === 'absolute' && a.pointerEvents !== 'none') h = Math.max(h, parseFloat(a.height) || 0); return h; });
        const mh = hs(m), th = hs(t); n.a1MouseMinTarget = Math.min(...mh); n.a1TouchMinTarget = Math.min(...th);
        if (Math.min(...th) < 43.5) faults.push(`A1 P.1024-touch has a ${Math.min(...th).toFixed(1)}px target`);
        if (!(mh.filter(h => h < 43.5).length > mh.length / 2)) faults.push('A1 P.1024-mouse is not dense: most of its controls are 44 px tall'); } }
    // A2 · wide screens use their width
    n.a2 = {};
    for (const w of [1920, 2560, 3440]) for (const k of [6, 17, 40]) {
      const am = document.querySelector(`[data-frame="9.G.${w}.${k}"] .am3[data-am3]`); if (!am) { faults.push(`A2 frame 9.G.${w}.${k} missing`); continue; }
      const canvas = am.querySelector('.am3-canvas'), stage = am.querySelector('.am3-stage'), vp = am.closest('.vp'), a = am._am;
      const nodes = [...am.querySelectorAll('.am3-n')].map(e => e.getBoundingClientRect()), sr = stage.getBoundingClientRect(), vr = vp.getBoundingClientRect();
      const span = Math.max(...nodes.map(r => r.right)) - Math.min(...nodes.map(r => r.left));
      const share = span / sr.width, screen = span / vr.width;
      n.a2[`${w}·${k}`] = { layout: am.dataset.tpl, detail: +am.dataset.detailLevel, typePx: Math.round(12 * a.zoom), stageShare: +share.toFixed(3), screenShare: +screen.toFixed(3) };
      if (share < 0.9) faults.push(`9.G.${w}.${k}: A2 the map spans ${(share * 100).toFixed(0)}% of its stage (under 90%)`);
      // v3.1.1 (C28): the map keeps the whole width; nothing stands beside it
      // (an open agent drawer takes its own 380 px column; that is the page's split, not a rail)
      const dw = vp.querySelector('.am-split > [data-am-drawer]')?.getBoundingClientRect().width || 0;
      if (vr.width - dw - sr.width > 48) faults.push(`9.G.${w}.${k}: C28 the stage is ${Math.round(vr.width - dw - sr.width)} px narrower than the screen (a rail?)`);
      if (span / (vr.width - dw) < 0.85) faults.push(`9.G.${w}.${k}: C28 the map spans ${(span / (vr.width - dw) * 100).toFixed(0)}% of the screen (under 85%)`);
      const cap = am.closest('[data-frame]').querySelector('.fold-cap, [data-fold-label], .vp-fold');
    }
    // A3 · dispatch is not a status and not a diff colour
    { const STATUS = ['#e53935', '#f07178', '#82d9a0', '#e5c07b', '#82b4ff', '#f73f35', '#3fb950', '#f85149', '#c81a1a'];
      const els = [...document.querySelectorAll('.am3-sig .k-dispatch, .am3-pill.k-dispatch')];
      for (const el of els) { const mc = getComputedStyle(el).getPropertyValue('--mc').trim().toLowerCase(); bump('a3DispatchMarks'); if (mc !== '#ffa2a7') faults.push(`${fidOf(el)}: A3 dispatch mark colour is ${mc}, expected text.bright #ffa2a7`); if (STATUS.includes(mc)) faults.push(`${fidOf(el)}: A3 dispatch uses a status or diff colour ${mc}`); }
      for (const head of document.querySelectorAll('.am3-sig .k-dispatch .head')) { const f = hex(getComputedStyle(head).fill); if (f !== '#ffa2a7') faults.push(`${fidOf(head)}: A3 dispatch packet is drawn ${f}`); }
      for (const pill of document.querySelectorAll('.am3-pill.k-dispatch')) { if (!/↓/.test(pill.textContent)) faults.push(`${fidOf(pill)}: A3 dispatch pill has no ↓`); }
      for (const pill of document.querySelectorAll('.am3-pill:not(.k-dispatch)')) { if (!/↑/.test(pill.textContent)) faults.push(`${fidOf(pill)}: A3 a status pill has no ↑`); }
      if (!els.length) faults.push('A3 no dispatch mark found to check');
      for (const lg of document.querySelectorAll('.am-legend')) { const kr = [...lg.querySelectorAll('.kr')].find(k => /dispatch/.test(k.textContent)); const sw = kr?.querySelector('.pk'); if (!sw) { faults.push(`${fidOf(lg)}: A3 legend has no dispatch swatch`); continue; } const cs = getComputedStyle(sw); if (hex(cs.backgroundColor) !== '#ffa2a7' && hex(cs.borderTopColor) !== '#ffa2a7') faults.push(`${fidOf(lg)}: A3 legend dispatch swatch is not #ffa2a7`); bump('a3LegendSwatches'); } }
    // A5 · sample counts agree
    { const plain = new Set();
      for (const vp of document.querySelectorAll('.vp')) {
        const fid = fidOf(vp), main = vp.querySelector('.utb-ctl-main'), m = main && (main.getAttribute('aria-label') || '').match(/(\d+) working/);
        const am = vp.querySelector('.am3[data-am3]');
        if (!am) { if (m) { plain.add(+m[1]); bump('a5BarsChecked'); } continue; }
        const a = am._am, all = [...a.M.byId.values()].filter(x => !x.job && !x.more && x.role !== 'director'), working = all.filter(x => x.st === 'working').length;
        const sum = am.querySelector('[data-am-sum] b')?.textContent.match(/(\d+) agents/), dir = ([...am.querySelectorAll('.am3-n.hub span')].map(e => e.textContent.trim()).find(t => /^\d+ agents$/.test(t)) || '').match(/(\d+) agents/), cap = (vp.closest('[data-frame]').querySelector('.frame-cap .fid')?.textContent || '').match(/(\d+) agents/);
        bump('a5MapsChecked');
        if (!sum || +sum[1] !== all.length) faults.push(`${fid}: A5 map summary says ${sum?.[1]} agents, the map holds ${all.length}`);
        if (!/\+ Director/.test(am.querySelector('[data-am-sum]').textContent)) faults.push(`${fid}: A5 map summary does not say "+ Director"`);
        if (!dir || +dir[1] !== all.length) faults.push(`${fid}: A5 Director node says ${dir?.[1]} agents, the map holds ${all.length}`);
        if (cap && +cap[1] !== all.length) faults.push(`${fid}: A5 frame caption says ${cap[1]} agents, the map holds ${all.length}`);
        if (m && +m[1] !== working && !vp.closest('[data-lab-frame]')) faults.push(`${fid}: A5 top bar says ${m[1]} working, the map shows ${working}`);
      }
      n.a5GlobalCounts = [...plain];
      if (plain.size > 1) faults.push(`A5 the top bar shows different agent counts for the same moment: ${[...plain].join(', ')}`); }
    // A6 · a pill is inside its own node and touches no other
    for (const am of document.querySelectorAll('.am3[data-am3]')) {
      const fid = fidOf(am), nodes = [...am.querySelectorAll('.am3-n')].map(el => ({ id: el.dataset.id, r: el.getBoundingClientRect() }));
      for (const p of am.querySelectorAll('.am3-pill')) {
        const r = p.getBoundingClientRect(), host = nodes.find(x => x.id === p.dataset.to); bump('a6Pills');
        if (!host) { faults.push(`${fid}: A6 pill "${p.textContent}" has no target node`); continue; }
        if (r.left < host.r.left - 1 || r.right > host.r.right + 1 || r.top < host.r.top - 1 || r.bottom > host.r.bottom + 1) faults.push(`${fid}: A6 pill "${p.textContent}" leaves its node ${host.id}`);
        for (const o of nodes) { if (o === host) continue; const w = Math.min(r.right, o.r.right) - Math.max(r.left, o.r.left), h = Math.min(r.bottom, o.r.bottom) - Math.max(r.top, o.r.top); if (w > 0.5 && h > 0.5) faults.push(`${fid}: A6 pill "${p.textContent}" covers node ${o.id}`); }
        if (!p.getAttribute('aria-label')) faults.push(`${fid}: A6 shortened pill has no full name`);
      }
    }
    // C6 · a popover opens from its trigger
    for (const pop of document.querySelectorAll('[data-pop], .menu.utb-menu')) {
      if (!vis(pop)) continue;
      const fid = fidOf(pop), vp = pop.closest('.vp'), anchor = pop.closest('[data-pop-anchor]') || pop.parentElement;
      const trig = [...anchor.querySelectorAll('[aria-haspopup], [aria-expanded], [aria-controls]')].find(t => !pop.contains(t) && vis(t)) || anchor;
      const pr = pop.getBoundingClientRect(), tr = trig.getBoundingClientRect(), ar = anchor.getBoundingClientRect(), vr = vp.getBoundingClientRect(); bump('c6OpenPopovers');
      const edge = Math.min(Math.abs(pr.right - tr.right), Math.abs(pr.left - tr.left), Math.abs(pr.right - ar.right), Math.abs(pr.left - ar.left));
      const clamped = pr.left - vr.left <= 5 || vr.right - pr.right <= 5;
      if (edge > 8 && !clamped) faults.push(`${fid}: C6 popover "${pop.getAttribute('aria-label')}" is ${edge.toFixed(0)}px from its trigger's edge`);
      const gap = pr.top - Math.max(tr.bottom, ar.bottom), gapT = Math.min(tr.top, ar.top) - pr.bottom;
      if (!(gap >= 2.5 && gap <= 6) && !(gapT >= 2.5 && gapT <= 6)) faults.push(`${fid}: C6 popover "${pop.getAttribute('aria-label')}" opens ${gap.toFixed(1)}px below its trigger (4 px expected)`);
      if (pr.left < vr.left - 0.5 || pr.right > vr.right + 0.5) faults.push(`${fid}: C6 popover "${pop.getAttribute('aria-label')}" leaves the frame`);
    }
    for (const b of document.querySelectorAll('[data-ver-toggle]')) { bump('c6VersionTriggers'); if (!/^Show \d+ more versions$/.test(b.getAttribute('aria-label') || '')) faults.push(`${fidOf(b)}: C6 the ▾ does not say what it opens`); if (!b.closest('.ver-chip')) faults.push(`${fidOf(b)}: C6 the ▾ is not inside the edge chip`); }
    // C9 · a list opens at its trigger's width
    for (const w of document.querySelectorAll('[data-t-select]')) {
      const trig = w.querySelector('[data-t-sel-trigger]'), list = w.querySelector('[data-t-sel-list]'); bump('c9Selects');
      const was = list.hidden; list.hidden = false; const lw = list.getBoundingClientRect().width, tw = trig.getBoundingClientRect().width, over = [...list.querySelectorAll('[role="option"]')].some(o => o.scrollWidth > o.clientWidth + 1); list.hidden = was;
      if (vis(trig) && Math.abs(lw - tw) > 1) faults.push(`${fidOf(w)}: C9 list is ${lw.toFixed(1)}px, its trigger ${tw.toFixed(1)}px`);
      if (vis(trig) && over) faults.push(`${fidOf(w)}: C9 an option is cut: the trigger is narrower than its widest option`);
    }
    // C7 · theme date picker
    for (const id of ['K.1440', 'K.411']) {
      const f = document.querySelector(`[data-frame="${id}"]`), ds = [...f.querySelectorAll('[data-t-date]')];
      if (ds.length < 5) faults.push(`${id}: C7 date picker shows ${ds.length} states, 5 expected`);
      if (!ds.some(d => vis(d.querySelector('.t-date-cal')))) faults.push(`${id}: C7 no open calendar`);
      if (!ds.some(d => d.classList.contains('is-invalid'))) faults.push(`${id}: C7 no invalid state`);
      if (!ds.some(d => d.classList.contains('is-disabled'))) faults.push(`${id}: C7 no disabled state`);
      if (!ds.some(d => d.querySelector('.t-date-input')?.value === 'All')) faults.push(`${id}: C7 no "All" default`);
      for (const c of f.querySelectorAll('[data-t-date-clear]')) if (!c.getAttribute('aria-label')) faults.push(`${id}: C7 clear button has no name`);
      for (const c of f.querySelectorAll('.t-date-input')) if (/\d{4}-\d{2}-\d{2}/.test(c.value)) faults.push(`${id}: C7 date shown as ${c.value}, not a short China date`);
      bump('c7DatePickers', ds.length);
    }
    // C4 · shipped / train series
    for (const ch of document.querySelectorAll('.fchart')) {
      const leg = [...ch.querySelectorAll('.fchart-leg-i')]; if (!leg.some(l => /^\s*train\s*$/.test(l.textContent))) continue; bump('c4Charts');
      const cls = name => { const l = leg.find(x => x.textContent.trim() === name); return l && [...l.querySelector('.ch-sw').classList].find(c => /^s\d$/.test(c)); };
      if (cls('train') !== 's1' || cls('shipped') !== 's2') faults.push(`${fidOf(ch)}: C4 train must be s1 and shipped s2 (found train ${cls('train')}, shipped ${cls('shipped')})`);
      if (leg[0].textContent.trim() !== 'train') faults.push(`${fidOf(ch)}: C4 legend does not list train first`);
      const seg = ch.querySelector('.fbar-stack .fbar-seg.s1'); if (seg && hex(getComputedStyle(seg).backgroundColor) !== '#f73f35') faults.push(`${fidOf(ch)}: C4 train bar is ${hex(getComputedStyle(seg).backgroundColor)}`);
    }
    if (!n.c4Charts) faults.push('C4 no shipped / train chart found');
    // C11 · icons
    for (const id of ['ic-chat', 'ic-card', 'ic-screen', 'ic-cal']) if (!document.getElementById(id)) faults.push(`C11 icon ${id} missing from the sprite`);
    for (const id of ['K.1440', 'K.411']) for (const k of ['chat', 'card', 'screen']) if (!document.querySelector(`[data-frame="${id}"] use[href="#ic-${k}"]`)) faults.push(`${id}: C11 icon ${k} not shown in the kit`);
    // C13 · the map fits: nodes clear of zone labels, edges clear of nodes, every edge ends on its nodes
    for (const am of document.querySelectorAll('.am3[data-am3]')) {
      const fid = fidOf(am), a = am._am, canvas = am.querySelector('.am3-canvas'), stage = am.querySelector('.am3-stage');
      if (stage.scrollWidth > stage.clientWidth + 1) faults.push(`${fid}: C13 the map scrolls sideways (${stage.scrollWidth} in ${stage.clientWidth})`);
      const box = new Map([[a.M.dir.id, a.L.hub], ...a.L.items.map(i => [i.n.id, i])]);
      const rects = [...box].map(([id, b]) => ({ id, x: b.x, y: b.y, r: b.x + b.w, b: b.y + b.h }));
      for (const rl of a.L.labels || []) { const el = [...am.querySelectorAll('.am3-rl')].find(e => e.dataset.key === rl.key); }
      const cr = canvas.getBoundingClientRect(), z = a.zoom || 1;
      for (const rl of am.querySelectorAll('.am3-rl')) { const lr = rl.getBoundingClientRect(); for (const el of am.querySelectorAll('.am3-n')) { const r = el.getBoundingClientRect(), w = Math.min(lr.right, r.right) - Math.max(lr.left, r.left), h = Math.min(lr.bottom, r.bottom) - Math.max(lr.top, r.top); if (w > 1 && h > 1) faults.push(`${fid}: C13 node ${el.dataset.id} overlaps the zone label "${rl.textContent.trim().slice(0, 16)}"`); } bump('c13ZoneLabels'); }
      for (const e of a.L.edges) {
        bump('c13Edges');
        const f = box.get(e.from), t = box.get(e.to), p0 = e.pts[0], p1 = e.pts[e.pts.length - 1], on = (p, b) => b && p[0] >= b.x - 2 && p[0] <= b.x + b.w + 2 && p[1] >= b.y - 2 && p[1] <= b.y + b.h + 2;
        if (!on(p0, f)) faults.push(`${fid}: C13 edge ${e.from} → ${e.to} does not start on ${e.from}`);
        if (!on(p1, t)) faults.push(`${fid}: C13 edge ${e.from} → ${e.to} does not end on ${e.to}`);
        // walk the polyline in 3 px steps; it may touch only its own two nodes
        for (let i = 1; i < e.pts.length; i++) { const [x0, y0] = e.pts[i - 1], [x1, y1] = e.pts[i], len = Math.hypot(x1 - x0, y1 - y0), steps = Math.max(1, Math.ceil(len / 3)); let hit = null;
          for (let s2 = 0; s2 <= steps && !hit; s2++) { const x = x0 + (x1 - x0) * s2 / steps, y = y0 + (y1 - y0) * s2 / steps; hit = rects.find(r => r.id !== e.from && r.id !== e.to && x > r.x + 2 && x < r.r - 2 && y > r.y + 2 && y < r.b - 2); }
          if (hit) { faults.push(`${fid}: C13 edge ${e.from} → ${e.to} passes through node ${hit.id}`); break; } }
      }
      // every frozen packet lies on a route between two drawn nodes
      for (const s of (JSON.parse(am.dataset.am3).signals || [])) { const from = a.vis(s.from), to = a.vis(s.to); if (!from || !to) { faults.push(`${fid}: C13 signal ${s.from} → ${s.to} has no visible end`); continue; } if (from === to) continue; const pts = a.route(from, to); bump('c13Routes'); const on = (p, b) => b && p[0] >= b.x - 2 && p[0] <= b.x + b.w + 2 && p[1] >= b.y - 2 && p[1] <= b.y + b.h + 2; if (!pts || !on(pts[0], box.get(from)) || !on(pts[pts.length - 1], box.get(to))) faults.push(`${fid}: C13 packet route ${from} → ${to} does not start and end on its nodes`); }
    }
    // C13 · every screen size × fleet size: no sideways overflow, one screen high, everyone who needs j3w1 on the first screen
    n.c13Fit = {};
    for (const [W, H] of [[3440, 1440], [2560, 1440], [1920, 1080], [1440, 900], [1024, 768], [768, 1024], [750, 665], [411, 793], [390, 844]]) for (const k of [6, 17, 40, 60, 80]) {
      const m = window.devRenovation.measureMap(W, H, k), key = `${W}×${H}·${k}`;
      n.c13Fit[key] = `${m.tpl}/${m.detail}${m.tight ? ' tight' : ''} · ${m.mapH}/${m.screenH} = ${(m.mapH / m.screenH).toFixed(2)} · width ${Math.round(m.used * 100)}% · ${m.folded} folded · ${m.nodes} drawn${m.zoom > 1 ? ` · ${Math.round(12 * m.zoom)} px` : ''} · newest log row ${m.logPeek}`;
      if (m.logPeek === 'shown' && m.mapH + m.peekPx > m.screenH + 0.5) faults.push(`${key}: C28 the map says the newest log row shows, but map ${m.mapH} + ${m.peekPx} px is over the screen's ${m.screenH}`);
      if (!['shown', 'below'].includes(m.logPeek)) faults.push(`${key}: C28 no log-peek answer`);
      if (m.mapW > m.stageW + 1) faults.push(`${key}: C13 map ${m.mapW}px wider than its stage ${m.stageW}px`);
      if (m.mapH > m.screenH + 0.5) faults.push(`${key}: C13 map is ${(m.mapH / m.screenH).toFixed(2)} screens high (one screen is the limit)`);
      if (!m.attnShown) faults.push(`${key}: C13 an agent waiting on j3w1 or failed is folded away`);
      if (!m.zonesShown) faults.push(`${key}: C13 a zone is missing from the map`);
      if (m.minText < 11.99) faults.push(`${key}: C13 text is ${m.minText}px (12 px is the floor)`);
      if (m.touch && m.minNodeH < 43.5) faults.push(`${key}: C13 a node is ${m.minNodeH}px tall on touch`);
    }
    // C16 · C17 · C18 · latency meter
    for (const m of document.querySelectorAll('section.lat[data-lat]')) {
      const fid = fidOf(m); bump('c17Meters');
      if (!m.querySelector('[data-lat-now] b')?.textContent.trim()) faults.push(`${fid}: C17 meter has no current value`);
      if (!m.querySelector('[data-lat-now] .sg[class*="g-"]')) faults.push(`${fid}: C17 meter value has no status glyph`);
      const plot = m.querySelector('[data-lat-plot]'); if (plot.getAttribute('role') !== 'img' || !/Last 5 minutes/.test(plot.getAttribute('aria-label') || '')) faults.push(`${fid}: C17 graph has no text alternative`);
      if (m.querySelectorAll('.lat-stats > div').length !== 4) faults.push(`${fid}: C17 stats are not median, p95, worst, lost`);
      if (m.querySelectorAll('svg path.lat-line').length !== 1) faults.push(`${fid}: C18 a graph must be one path`);
      const line = m.querySelector('.lat-line'); if (vis(m) && hex(getComputedStyle(line).stroke) !== (m.dataset.state === 'stale' ? '#a3676b' : '#f73f35')) faults.push(`${fid}: C17 series colour is ${hex(getComputedStyle(line).stroke)}`);
      const warn = m.querySelector('.lat-warn'); if (!warn || !/150 ms/.test(warn.textContent)) faults.push(`${fid}: C17 no labelled 150 ms line`);
      if (vis(m) && m.scrollWidth > m.clientWidth + 1) faults.push(`${fid}: C17 meter overflows its panel`);
      if (m.dataset.state === 'offline' && !/offline/.test(m.querySelector('[data-lat-now]').textContent)) faults.push(`${fid}: C17 offline state does not say offline`);
      if (m.dataset.state === 'stale' && !/last \d+ ms · \d\d:\d\d/.test(m.querySelector('[data-lat-note]').textContent)) faults.push(`${fid}: C17 stale state does not give the last value and time`);
    }
    for (const id of ['10.L-411', '10.L-750', '10.L-1440']) { const f = document.querySelector(`[data-frame="${id}"]`); const got = f ? [...f.querySelectorAll('section.lat')].map(m => m.dataset.state).join(',') : 'missing'; if (got !== 'live,stale,warning,offline') faults.push(`${id}: C17 states drawn: ${got}`); }
    for (const sp of document.querySelectorAll('.lat-strip')) { if (!vis(sp)) continue; bump('c17Strips'); const r = sp.getBoundingClientRect(); if (r.height < 43.5) faults.push(`${fidOf(sp)}: C17 the Fold cover row is ${r.height.toFixed(1)}px tall`); if (!sp.getAttribute('aria-controls') || !document.getElementById(sp.getAttribute('aria-controls'))) faults.push(`${fidOf(sp)}: C17 the row does not name the sheet it opens`); }
    { const f = document.querySelector('[data-frame="10.1"]'); if (!f?.querySelector('.lat-strip')) faults.push('10.1: C17 no latency row under the phone keys'); for (const id of ['10.4', '10.5']) if (!document.querySelector(`[data-frame="${id}"] .ph-side section.lat`)) faults.push(`${id}: C17 no meter in the side panel`); if (!vis(document.querySelector('[data-frame="10.1-sheet"] .lat-sheet section.lat'))) faults.push('10.1-sheet: C17 the sheet is not open'); }
    // v3.2.4: System draws no link time, chip, mini graph or meter (PES-Y R1 left out); rule 3.2.4-S checks none is left there
    // C8 · the scrollbar is the webkit one in this engine
    { const el = document.querySelector('.t-scroll, .wait-scroll') || document.documentElement, th = getComputedStyle(el, '::-webkit-scrollbar-thumb').backgroundColor; n.c8Thumb = hex(th); if (hex(th) !== '#c81a1a') faults.push(`C8 scrollbar thumb at rest is ${hex(th)}`); if (CSS.supports('selector(::-webkit-scrollbar)') && getComputedStyle(el).scrollbarColor !== 'auto') faults.push(`C8 scrollbar-color is set (${getComputedStyle(el).scrollbarColor}) where ::-webkit-scrollbar rules apply: the hover colour would never show`); }
    return { faults, n };
  });
  v31Faults.push(...r31.faults); Object.assign(v31, r31.n);
  // A4 · every sample command exists in the OS registry; DRAINED belongs to the Orca apply
  { const regPath = join(homedir(), 'dev', 'os', 'kit', 'lib', 'ce_dev', 'registry.py');
    const cmds = await page.evaluate(() => [...new Set([...document.querySelectorAll('.vp code, .vp kbd, .vp pre, .vp [data-copy]')].map(e => e.textContent.trim()).filter(t => /(^|\s)omctl\s/.test(t)))]);
    v31.a4Commands = cmds;
    if (!existsSync(regPath)) { v31.a4Registry = 'not readable: commands NOT verified'; v31Faults.push('A4 the OS registry could not be read, so the sample commands are unverified'); }
    else {
      const reg = readFileSync(regPath, 'utf8'), specs = new Set([...reg.matchAll(/CommandSpec\(\(([^)]*)\)/g)].map(m => m[1].replace(/['\s]/g, '').replace(/,$/, '').split(',').join(' ')));
      const opts = new Map(); for (const m of reg.matchAll(/^\s*\(((?:'[a-z0-9-]+',?\s*)+)\):\s*\(([^)]*)\)/gm)) { const k = m[1].replace(/['\s]/g, '').replace(/,$/, '').split(',').join(' '); opts.set(k, [...(opts.get(k) || []), ...[...m[2].matchAll(/'(--[a-z0-9-]+)/g)].map(x => x[1])]); }
      v31.a4RegistryCommands = specs.size;
      for (const c of cmds) {
        const words = c.replace(/^sudo\s+/, '').split(/\s+/).slice(1), path = []; for (const w of words) { if (w.startsWith('-')) break; path.push(w); }
        let key = path.join(' '); while (key && !specs.has(key)) key = key.split(' ').slice(0, -1).join(' ');
        if (!key || key !== path.join(' ')) { v31Faults.push(`A4 "${c}" is not a registered OS command`); continue; }
        for (const f of words.filter(w => w.startsWith('--'))) if (!(opts.get(key) || []).includes(f)) v31Faults.push(`A4 "${c}": ${f} is not an option of omctl ${key}`);
        if (/ apply\b/.test(c) && /^omctl host update apply/.test(c.replace(/^sudo\s+/, '')) && !/^sudo /.test(c)) v31Faults.push(`A4 "${c}" must run with sudo`);
      }
    }
    const step = await page.evaluate(() => { const f = document.querySelector('[data-frame="7.4-411"], [data-frame^="7.4"]'); const all = [...document.querySelectorAll('[data-frame^="7."] .vp')].filter(v => /DRAINED/.test(v.textContent)); return { frames: all.length, bad: all.filter(v => !/sudo omctl host update apply --(orca|all)/.test(v.textContent)).map(v => v.closest('[data-frame]').dataset.frame), release: [...document.querySelectorAll('[data-frame^="7."] .vp')].filter(v => /release plan/i.test(v.textContent) && /DRAINED/.test(v.textContent)).length, title: [...document.querySelectorAll('[data-frame^="7."] .vp')].some(v => /#750 \(One top-bar style\): update Orca on dev/.test(v.textContent)) }; });
    v31.a4DrainedFrames = step.frames;
    if (!step.frames) v31Faults.push('A4 no Steps frame asks for DRAINED');
    if (step.bad.length) v31Faults.push(`A4 DRAINED is asked without the Orca apply command in ${step.bad.join(', ')}`);
    if (!step.title) v31Faults.push('A4 the sample step is not "#750 (One top-bar style): update Orca on dev"'); }
  // C13 · a packet follows the cards after a relayout: add an agent, resize, send a signal
  { await page.locator('[data-lab-act="add"]').click(); await page.waitForTimeout(200);
    for (const w of [1024, 411, 1920]) {
      await page.locator('[data-lab-width]').evaluate((el, w) => { el.value = w; el.dispatchEvent(new Event('input', { bubbles: true })); }, w);
      await page.waitForTimeout(220);
      await page.locator('[data-lab-sig="dispatch"]').click(); await page.waitForTimeout(140);
      const r = await lab.evaluate(f => { const am = f.querySelector('.am3[data-am3]'), a = am._am, head = am.querySelector('.am3-sig .head'), trail = am.querySelector('.am3-sig .trail'); if (!head) return { ok: false, why: 'no packet' };
        const box = new Map([[a.M.dir.id, a.L.hub], ...a.L.items.map(i => [i.n.id, i])]), on = (p, b) => b && p[0] >= b.x - 2 && p[0] <= b.x + b.w + 2 && p[1] >= b.y - 2 && p[1] <= b.y + b.h + 2;
        const to = a.vis('wk-750b'), pts = a.route('director', to), m = trail.getAttribute('d').match(/^M([\d.]+) ([\d.]+)/), start = [+m[1], +m[2]];
        const near = pts.some((p, i) => i && (() => { const [x0, y0] = pts[i - 1], [x1, y1] = p, t = Math.max(0, Math.min(1, ((start[0] - x0) * (x1 - x0) + (start[1] - y0) * (y1 - y0)) / (((x1 - x0) ** 2 + (y1 - y0) ** 2) || 1))); return Math.hypot(x0 + (x1 - x0) * t - start[0], y0 + (y1 - y0) * t - start[1]) < 1.5; })());
        const want = 'M' + pts.map(p => p[0].toFixed(1) + ' ' + p[1].toFixed(1)).join('L'), len = pts.reduce((s, p, i) => i ? s + Math.abs(p[0] - pts[i - 1][0]) + Math.abs(p[1] - pts[i - 1][1]) : 0, 0), an = head.getAnimations(), kf = an[0]?.effect.getKeyframes() || [];
        const flies = an.length === 1 && kf.length === pts.length && kf.every((k, i) => { const m = (k.transform || '').match(/^translate\(([-\d.]+)px, ([-\d.]+)px\)$/); return m && Math.abs(+m[1] - pts[i][0]) < 0.06 && Math.abs(+m[2] - pts[i][1]) < 0.06; }) && an[0].effect.getTiming().duration === Math.round(Math.max(1200, Math.min(2800, len * 5.5)));
        return { ok: on(pts[0], box.get('director')) && on(pts[pts.length - 1], box.get(to)) && near && trail.getAttribute('d') === want && flies, why: `route ${JSON.stringify(pts[0])} → ${JSON.stringify(pts[pts.length - 1])}, packet on route: ${near}, lit route is the route: ${trail.getAttribute('d') === want}, head flies corner to corner in the right time: ${flies}`, tpl: am.dataset.tpl }; });
      if (!r.ok) v31Faults.push(`[lab ${w}] C13 after add + resize the packet is displaced (${r.why})`);
      (v31.c13RelayoutPackets ||= []).push(`${w}: ${r.tpl}, on its route`);
      await page.waitForTimeout(3300);
      const pill = await lab.evaluate(f => { const am = f.querySelector('.am3[data-am3]'), p = am.querySelector('.am3-pill'); if (!p) return 'no pill'; const h = am.querySelector(`.am3-n[data-id="${p.dataset.to}"]`).getBoundingClientRect(), r = p.getBoundingClientRect(); return r.left >= h.left - 1 && r.right <= h.right + 1 && r.top >= h.top - 1 && r.bottom <= h.bottom + 1 ? 'ok' : 'pill outside its node'; });
      if (pill !== 'ok') v31Faults.push(`[lab ${w}] C13 after add + resize: ${pill}`);
    }
    await page.locator('[data-lab-act="remove"]').click();
    await page.locator('[data-lab-width]').evaluate(el => { el.value = 1440; el.dispatchEvent(new Event('input', { bubbles: true })); }); await page.waitForTimeout(200); }
  // C10 · C17 · C18 · the live deck: the map plays a sample stream, meters tick every 2 s, nothing off screen is redrawn
  { const live = await browser.newPage({ viewport: { width: 1600, height: 1000 }, colorScheme: 'dark' });
    const errs = []; live.on('pageerror', e => errs.push(e.message)); live.on('console', m => { if (m.type() === 'error') errs.push(m.text()); });
    await live.goto(pathToFileURL(targetPath).href); await live.evaluate(() => document.fonts.ready); await live.waitForTimeout(300);
    await live.locator('[data-scale="act"]').click();
    const mapF = live.locator('[data-frame="9.C-1440-new"]'); await mapF.scrollIntoViewIfNeeded(); await live.waitForTimeout(300);
    const snapL = () => mapF.evaluate(f => ({ pos: [...f.querySelectorAll('.am3-n')].map(e => e.dataset.id + e.style.transform + e.style.width).join('|'), rows: f.querySelectorAll('.am-log-row').length, first: f.querySelector('.am-log-row')?.textContent || '', anims: document.getAnimations().filter(a => a.playState === 'running').length }));
    const s0 = await snapL(); let changes = 0, prev = s0.first, maxRows = s0.rows, sawPacket = false, sawPill = false; const liveProps = new Set(), pktDur = new Set();
    const propsNow = () => mapF.evaluate(f => { const skip = ['offset', 'easing', 'composite', 'computedOffset']; const an = document.getAnimations().filter(a => a.playState === 'running' && f.contains(a.effect?.target)); return { props: [...new Set(an.flatMap(a => a.effect.getKeyframes().flatMap(k => Object.keys(k))).filter(k => !skip.includes(k)))], pkt: an.filter(a => a.effect.target.matches?.('.am3-sig .head')).map(a => a.effect.getTiming().duration) }; });
    let maxFly = 0; const tLive = Date.now(); for (let i = 0; i < 80; i++) { await live.waitForTimeout(250); const s = await snapL(); maxFly = Math.max(maxFly, await mapF.locator('.am3-sig .head').count()); if (s.first !== prev) { changes++; prev = s.first; } maxRows = Math.max(maxRows, s.rows); if (s.pos !== s0.pos) { v31Faults.push('C10 a node moved while the map played its stream'); break; } sawPacket ||= (await mapF.locator('.am3-sig .head').count()) > 0; sawPill ||= (await mapF.locator('.am3-pill').count()) > 0; const pn = await propsNow(); pn.props.forEach(x => liveProps.add(x)); pn.pkt.forEach(x => pktDur.add(x)); }
    // v3.1 (D57, D63): everything that moves while the map plays is a transform or an opacity animation.
    // v3.1.1 (C22 · D72): a packet is one of them, 1200–2800 ms; the stream leaves 3–5 s between events; two packets in flight at most
    v31.c10LiveAnimatedProperties = [...liveProps].sort(); v31.c10PacketDurationsMs = [...pktDur].sort((a, b) => a - b);
    for (const x of liveProps) if (!['transform', 'opacity'].includes(x)) v31Faults.push(`C10 the playing map animates ${x}; only transform and opacity may move`);
    if (!pktDur.size) v31Faults.push('C10 no packet was seen as a running animation');
    for (const d of pktDur) if (d < 1200 || d > 2800) v31Faults.push(`C22 a packet takes ${d} ms; 1200–2800 ms expected`);
    const liveSecs = (Date.now() - tLive) / 1000, gap = liveSecs / Math.max(1, changes);
    v31.c22Events = `${changes} in ${liveSecs.toFixed(0)} s, one every ${gap.toFixed(1)} s`; v31.c10LogRowsMax = maxRows; v31.c22MaxPacketsInFlight = maxFly;
    if (changes < 3 || gap < 2.9 || gap > 5.6) v31Faults.push(`C22 ${changes} events in ${liveSecs.toFixed(0)} s, one every ${gap.toFixed(1)} s; one every 3–5 s expected`);
    if (maxFly > 2) v31Faults.push(`C22 ${maxFly} packets were in flight at once on one map (two at most)`);
    if (maxRows > 6) v31Faults.push(`C10 the session log grew to ${maxRows} rows (cap 6)`);
    if (!sawPacket || !sawPill) v31Faults.push(`C10 the stream showed ${sawPacket ? 'a' : 'no'} packet and ${sawPill ? 'a' : 'no'} pill`);
    const work = await mapF.evaluate(f => { const el = f.querySelector('.am3-n.s-working .sm, .am3-n.s-working .stw i'); const an = el ? el.getAnimations() : []; return { n: an.length, props: an.flatMap(a => a.effect.getKeyframes().flatMap(k => Object.keys(k))).filter(k => !['offset', 'easing', 'composite', 'computedOffset'].includes(k)), dur: an[0]?.effect.getTiming().duration }; });
    v31.c10WorkingMotion = work;
    if (!work.n) v31Faults.push('C10 a working agent shows no motion');
    if (work.props.some(p => p !== 'opacity' && p !== 'transform')) v31Faults.push(`C10 working motion animates ${[...new Set(work.props)].join(', ')} (transform and opacity only)`);
    if (work.dur > 2000) v31Faults.push(`C10 working motion cycle is ${work.dur} ms (2 s at most)`);
    // the still gallery frames keep their frozen signals
    const frozen = await live.evaluate(() => { const am = document.querySelector('[data-frame="9.G.1440.17"] .am3[data-am3], [data-frame="9.G.1920.40"] .am3[data-am3]'); return am ? am._am.cfg.live === true : null; });
    if (frozen !== false) v31Faults.push('C10 a gallery still frame is playing the stream');
    // latency: the meter on screen ticks; one far below the screen is not redrawn
    const sysF = live.locator('[data-frame="10.4"]'); await sysF.scrollIntoViewIfNeeded(); await live.waitForTimeout(400);
    const d0 = await live.evaluate(() => ({ on: document.querySelector('[data-frame="10.4"] section.lat .lat-line').getAttribute('d'), off: document.querySelector('[data-frame="V.1440.phone"] section.lat .lat-line').getAttribute('d'), txt: document.querySelector('[data-frame="10.4"] section.lat').getAttribute('aria-label') }));
    await live.waitForTimeout(4600);
    const d1 = await live.evaluate(() => { const chip = document.querySelector('[data-frame="10.4"] section.lat'), svg = chip.querySelector('svg'); const an = svg.getAnimations(); return { on: chip.querySelector('.lat-line').getAttribute('d'), off: document.querySelector('[data-frame="V.1440.phone"] section.lat .lat-line').getAttribute('d'), anim: an.length, props: an.flatMap(a => a.effect.getKeyframes().flatMap(k => Object.keys(k))).filter(k => !['offset', 'easing', 'composite', 'computedOffset'].includes(k)), dur: an[0]?.effect.getTiming().duration, paths: chip.querySelectorAll('path.lat-line').length, offVisible: (() => { const r = document.querySelector('[data-frame="V.1440.phone"]').getBoundingClientRect(); return r.bottom > 0 && r.top < innerHeight; })() }; });
    if (d1.on === d0.on) v31Faults.push('C18 the on-screen link graph did not update in 4.6 s');
    if (!d1.offVisible && d1.off !== d0.off) v31Faults.push('C18 a meter that is off screen was redrawn');
    if (d1.offVisible) v31Faults.push('C18 the off-screen test frame was on screen: test is void');
    if (d1.anim !== 1 || d1.props.some(p => p !== 'transform') || d1.dur !== 2000) v31Faults.push(`C18 graph movement: ${d1.anim} animations on ${[...new Set(d1.props)].join(', ')} for ${d1.dur} ms (one transform animation of 2000 ms expected)`);
    v31.c18 = { graphUpdated: d1.on !== d0.on, offScreenUntouched: d1.off === d0.off, movement: `${d1.anim} animation · ${[...new Set(d1.props)].join(',')} · ${d1.dur} ms` };
    // the Animation button stops everything
    await live.locator('button[data-am-play]').click(); await live.waitForTimeout(2600);
    const st0 = await live.evaluate(() => document.querySelector('[data-frame="10.4"] section.lat .lat-line').getAttribute('d')); await live.waitForTimeout(2600);
    const st1 = await live.evaluate(() => ({ d: document.querySelector('[data-frame="10.4"] section.lat .lat-line').getAttribute('d'), anims: document.getAnimations().filter(a => a.playState === 'running' && a.effect?.target?.closest?.('.am3, [data-lat]')).length }));
    if (st1.d !== st0 || st1.anims) v31Faults.push(`C10 the Animation button did not stop the deck (${st1.anims} animations still running)`);
    if (errs.length) v31Faults.push(`live deck console errors: ${errs.slice(0, 3).join(' | ')}`);
    v31.liveDeckConsoleErrors = errs.length;
    await live.close();
    // reduced motion: events and values still arrive, nothing moves
    const rm = await browser.newPage({ viewport: { width: 1600, height: 1000 }, colorScheme: 'dark', reducedMotion: 'reduce' });
    await rm.goto(pathToFileURL(targetPath).href); await rm.evaluate(() => document.fonts.ready); await rm.waitForTimeout(300); await rm.locator('[data-scale="act"]').click();
    const rmMap = rm.locator('[data-frame="9.C-1440-new"]'); await rmMap.scrollIntoViewIfNeeded(); await rm.waitForTimeout(200);
    const r0 = await rmMap.evaluate(f => f.querySelector('.am-log-row')?.textContent || ''); let rmPacket = false, rmAnims = 0, rmPill = false;
    for (let i = 0; i < 18; i++) { await rm.waitForTimeout(500); rmPacket ||= (await rmMap.locator('.am3-sig .head').count()) > 0; rmPill ||= (await rmMap.locator('.am3-pill').count()) > 0; rmAnims = Math.max(rmAnims, await rm.evaluate(() => document.getAnimations().filter(a => a.playState === 'running').length)); }
    const r1 = await rmMap.evaluate(f => f.querySelector('.am-log-row')?.textContent || '');
    if (r1 === r0) v31Faults.push('C10 reduced motion: no log row appeared');
    if (!rmPill) v31Faults.push('C10 reduced motion: no pill appeared');
    if (rmPacket) v31Faults.push('C10 reduced motion: a packet travelled');
    if (rmAnims) v31Faults.push(`C10 reduced motion: ${rmAnims} animations running`);
    const rmSys = rm.locator('[data-frame="10.4"]'); await rmSys.scrollIntoViewIfNeeded(); await rm.waitForTimeout(300);
    const q0 = await rm.evaluate(() => document.querySelector('[data-frame="10.4"] section.lat .lat-line').getAttribute('d')); await rm.waitForTimeout(4600);
    const q1 = await rm.evaluate(() => ({ d: document.querySelector('[data-frame="10.4"] section.lat .lat-line').getAttribute('d'), anims: document.getAnimations().filter(a => a.playState === 'running').length }));
    if (q1.d === q0) v31Faults.push('C17 reduced motion: the meter stopped updating');
    if (q1.anims) v31Faults.push(`C17 reduced motion: ${q1.anims} animations running on the meter`);
    v31.reducedMotion = { logRowAppeared: r1 !== r0, pillAppeared: rmPill, packetTravelled: rmPacket, runningAnimations: rmAnims, meterStillUpdates: q1.d !== q0 };
    await rm.close(); }
  // C10 · C17 · C18 · what the animation costs. A browser of its own, so no other page of this run is counted.
  // CPU is the processes' own CPU time (CDP SystemInfo.getProcessInfo) as a share of one core; main thread is the renderer's task time.
  // Frame rate is probed in a second window, so the probe's own requestAnimationFrame loop is not in the CPU figure.
  // Headless Chromium draws in software here (no GPU), so the "GPU" process figure is software compositing: an upper bound. Recorded, not judged.
  { const b2 = await chromium.launch({ executablePath: process.env.CHROMIUM || '/usr/bin/chromium' });
    try {
      const pg = await b2.newPage({ viewport: { width: 1500, height: 1000 }, colorScheme: 'dark' });
      await pg.goto(pathToFileURL(targetPath).href); await pg.evaluate(() => document.fonts.ready); await pg.waitForTimeout(300); await pg.locator('[data-scale="act"]').click();
      const bc = await b2.newBrowserCDPSession(), cdp = await pg.context().newCDPSession(pg); await cdp.send('Performance.enable');
      const procs = async () => (await bc.send('SystemInfo.getProcessInfo')).processInfo;
      const metric = async () => Object.fromEntries((await cdp.send('Performance.getMetrics')).metrics.map(m => [m.name, m.value]));
      const measure = async (sel, secs = 10) => {
        await pg.locator(sel).first().evaluate(el => el.scrollIntoView({ block: 'center' })); await pg.waitForTimeout(2500);
        const p0 = await procs(), m0 = await metric(), t0 = Date.now(); await pg.waitForTimeout(secs * 1000); const p1 = await procs(), m1 = await metric(), dt = (Date.now() - t0) / 1000;
        const cpu = t => +p1.filter(x => x.type === t).reduce((a, x) => a + (x.cpuTime - (p0.find(y => y.id === x.id)?.cpuTime || 0)), 0).toFixed(3);
        const pct = v => +(v / dt * 100).toFixed(1);
        const running = await pg.evaluate(() => document.getAnimations().filter(a => a.playState === 'running').length);
        await pg.evaluate(() => { window.__f = 0; window.__long = 0; let last = performance.now(); const tick = t => { window.__f++; if (t - last > 34) window.__long++; last = t; window.__raf = requestAnimationFrame(tick); }; window.__raf = requestAnimationFrame(tick); });
        const f0 = Date.now(); await pg.waitForTimeout(4000);
        const f = await pg.evaluate(() => { cancelAnimationFrame(window.__raf); return { frames: window.__f, long: window.__long }; });
        return { rendererCpuPct: pct(cpu('renderer')), gpuProcessCpuPct: pct(cpu('GPU')), mainThreadPct: pct(m1.TaskDuration - m0.TaskDuration), scriptPct: pct(m1.ScriptDuration - m0.ScriptDuration), styleLayoutPct: pct(m1.RecalcStyleDuration - m0.RecalcStyleDuration + m1.LayoutDuration - m0.LayoutDuration), runningAnimations: running, fps: +(f.frames / ((Date.now() - f0) / 1000)).toFixed(1), framesOver34ms: f.long, seconds: +dt.toFixed(1) };
      };
      await pg.locator('[data-lab-set="40"]').click(); await pg.waitForTimeout(400);
      const cpu = { note: 'headless Chromium, software rendering, no GPU, 1500 × 1000 window, the whole deck loaded; shares of one core' };
      cpu.map40Animating = await measure('[data-frame="9.lab"] .am3');
      cpu.system1440Animating = await measure('[data-frame="14.A-1440-deg"] .topo-wrap');
      cpu.phone1440MeterAnimating = await measure('[data-frame="10.5"] section.lat');
      // the same frames with the rest of the deck taken off the page: what one page costs, without the deck's 135 other frames
      const alone = async sel => pg.evaluate(sel => { for (const e of document.querySelectorAll('[data-alone-hide]')) { e.style.display = ''; e.removeAttribute('data-alone-hide'); } if (!sel) return; let n = document.querySelector(sel); while (n && n !== document.body) { for (const sib of n.parentElement.children) if (sib !== n && !/^(SCRIPT|STYLE)$/.test(sib.tagName) && getComputedStyle(sib).display !== 'none') { sib.dataset.aloneHide = '1'; sib.style.display = 'none'; } n = n.parentElement; } }, sel);
      await alone('[data-frame="9.lab"]'); cpu.map40AnimatingAlone = await measure('[data-frame="9.lab"] .am3');
      await alone('[data-frame="14.A-1440-deg"]'); cpu.system1440AnimatingAlone = await measure('[data-frame="14.A-1440-deg"] .topo-wrap');
      await alone(''); await pg.waitForTimeout(300);
      await pg.locator('button[data-am-play]').click(); await pg.waitForTimeout(2500);
      cpu.map40AnimationOff = await measure('[data-frame="9.lab"] .am3', 6);
      cpu.system1440AnimationOff = await measure('[data-frame="14.A-1440-deg"] .topo-wrap', 6);
      v31.cpu = cpu;
      // a frame that is off screen rests: nothing of it animates (D63)
      const rest = await pg.evaluate(() => { const off = [...document.querySelectorAll('[data-frame]')].filter(f => { const r = f.getBoundingClientRect(); return r.bottom < -400 || r.top > innerHeight + 400; }); return { off: off.length, resting: off.filter(f => f.hasAttribute('data-rest')).length, runningOff: document.getAnimations().filter(a => a.playState === 'running' && off.some(f => f.contains(a.effect?.target))).length }; });
      v31.offScreenFrames = rest;
      if (rest.off < 50 || rest.resting !== rest.off || rest.runningOff) v31Faults.push(`D63 off-screen frames still animate (${rest.resting} of ${rest.off} resting, ${rest.runningOff} animations running off screen)`);
    } finally { await b2.close(); } }
  // C19 · D69 · "in review" is true white (#f9faf9) with the i glyph and its word; it never renders in the blue of "working" (--info)
  { const c19 = await page.evaluate(() => {
      const hex = c => { const m = c.match(/[\d.]+/g).map(Number); return '#' + m.slice(0, 3).map(v => Math.round(v).toString(16).padStart(2, '0')).join(''); };
      const INFO = '#82b4ff', REV = '#f9faf9', faults = [], fid = el => el.closest('[data-frame]')?.dataset.frame || 'deck'; let marks = 0, words = 0, fills = 0, nodes = 0;
      const root = getComputedStyle(document.documentElement);
      if (root.getPropertyValue('--review').trim().toLowerCase() !== REV) faults.push(`--review is "${root.getPropertyValue('--review').trim()}", not ${REV}`);
      // 1 every element whose class says review: the text colour is the review white
      for (const el of document.querySelectorAll('.t-review, .st.p-review, .st.p-review > span, .badge.p-review, .badge.p-review .sg, .am3-n.s-review .sm, .am3-n.s-review .stw, .am3-n .r, .am3-rl .r')) {
        if (!el.closest('.vp')) continue; const c = hex(getComputedStyle(el).color); marks++;
        if (c !== REV) faults.push(`${fid(el)}: review mark <${el.className}> is ${c}, not ${REV}`); }
      for (const el of document.querySelectorAll('.badge.p-review')) { const b = hex(getComputedStyle(el).borderTopColor); if (b !== REV) faults.push(`${fid(el)}: review badge border is ${b}`); }
      nodes = document.querySelectorAll('.vp .am3-n.s-review').length;
      // 2 fills: the same white at reduced strength, a neutral grey, never blue
      for (const el of document.querySelectorAll('.vp .fb-review, .vp .tl-seg.k-review')) { const bg = getComputedStyle(el).backgroundColor, m = bg.match(/[\d.]+/g).map(Number).slice(0, 3).map(v => /^color\(/.test(bg) ? Math.round(v * 255) : v); fills++;
        if (Math.max(m[0], m[1], m[2]) - Math.min(m[0], m[1], m[2]) > 14 || m[0] < 120 || m[0] > 235) faults.push(`${fid(el)}: review fill <${el.className}> is rgb(${m.slice(0, 3).join(', ')}), not the review white at reduced strength`); }
      // 3 wherever the words "in review" are written as a state, neither the words nor the glyph beside them are blue, and the glyph is i
      const tw = document.createTreeWalker(document.getElementById('app'), NodeFilter.SHOW_TEXT);
      for (let n = tw.nextNode(); n; n = tw.nextNode()) { if (!/^(\d+\s+)?in review$/.test(n.textContent.trim())) continue; const el = n.parentElement; if (!el.closest('.vp') || !el.getClientRects().length) continue; words++;
        if (hex(getComputedStyle(el).color) === INFO) faults.push(`${fid(el)}: the words "in review" are drawn in --info`);
        const g = el.previousElementSibling?.matches?.('.sg, i') ? el.previousElementSibling : el.querySelector(':scope > i, :scope > .sg') || el.parentElement.querySelector(':scope > .sg, :scope > i');
        if (g && g.matches('.sg')) { if (hex(getComputedStyle(g).color) === INFO) faults.push(`${fid(el)}: the glyph beside "in review" is drawn in --info`); if (!g.classList.contains('g-review')) faults.push(`${fid(el)}: "in review" carries the glyph ${g.className}, not g-review`); } }
      // 4 nothing blue carries the i of review: a blue "i" glyph is only ever the plain info note
      for (const g of document.querySelectorAll('.vp .am3-n .sm > .sg, .vp .am3-n .stw > .sg')) if (g.classList.contains('g-review') && hex(getComputedStyle(g).color) === INFO) faults.push(`${fid(g)}: a map node shows a blue i`);
      // 5 working stays blue with ◐
      const w = document.querySelector('.vp .st.p-working'); if (w && hex(getComputedStyle(w).color) !== INFO) faults.push('working is no longer --info');
      return { faults, marks, words, fills, nodes };
    });
    v31.c19 = { reviewMarks: c19.marks, inReviewWords: c19.words, reviewFills: c19.fills, reviewMapNodes: c19.nodes };
    for (const f of c19.faults) v31Faults.push('C19 ' + f);
    if (c19.marks < 20 || c19.words < 10 || c19.fills < 8 || c19.nodes < 4) v31Faults.push(`C19 the rule found too little to check (${JSON.stringify(v31.c19)})`);
  }
  // C20 · D69 · kit hardening (drift report K1, K2). K1: a frame sets its own colour and base type (13px/18px), whatever page it
  // sits in. K2: every kit component computes the same font size, line height, weight, style, letter spacing, face and colour whether
  // it is mounted on its own, in a field label, in a table cell, in a chart table cell, in a disclosure, in a disclosure's summary or
  // in a foreign block (italic bold 19px/31px serif). Status marks are text: they take the size of their line; their colour is checked.
  { const c20 = await page.evaluate(() => {
  const kit = document.querySelector('[data-frame="K.1440"] .vp'), app = document.getElementById('app'); if (!kit) return { faults: ['no K.1440 frame'], checked: 0 };
  // component root to clone → the parts whose computed values are compared
  const COMPONENTS = [['.btn:not(.pri)', ['.btn']], ['.btn.pri', ['.btn']], ['.brand-btn', ['.brand-btn']], ['.chip', ['.chip']], ['.seg', ['button']], ['.inp', ['.inp']],
    ['[data-t-select]', ['.t-sel-btn', '.t-sel-list', '.t-sel-opt', '.t-sel-opt small']], ['.t-date', ['.t-date-input', '.t-date-cal', '.t-date-day', '.t-date-nav']],
    ['.sw', ['.sw']], ['.cbx', ['.cbx']], ['.badge', ['.badge']], ['.menu', ['.menu-item']], ['.st.p-review', ['.st', '.sg']], ['.st.p-working', ['.st', '.sg']]];
  const HOSTS = { plain: '<div data-host></div>', field: '<label class="fld"><span>Label</span><span data-host></span></label>', tableCell: '<table class="tbl"><tbody><tr><td data-host></td></tr></tbody></table>',
    chartCell: '<table class="chart-tbl"><tbody><tr><td data-host></td></tr></tbody></table>', disclosure: '<details class="disc" open><summary><span>Summary</span></summary><div data-host></div></details>', summary: '<details class="disc" open><summary data-host></summary></details>',
    foreign: '<div style="font: italic 700 19px/31px serif; color: rgb(1, 2, 3); letter-spacing: 3px" data-host></div>' };
  const PROPS = ['font-size', 'line-height', 'color', 'font-family', 'font-weight', 'font-style', 'letter-spacing'];
  const box = document.createElement('div'); box.style.cssText = 'position:absolute;left:-99999px;top:0;width:1440px';
  box.innerHTML = `<div class="vp" data-w="1440" style="width:1440px">${Object.entries(HOSTS).map(([k, h]) => `<div data-case="${k}">${h}</div>`).join('')}</div>`;
  // the base itself (K1): a frame inside a foreign page still has the kit's colour and type
  const outer = document.createElement('div'); outer.style.cssText = 'font: italic 700 19px/31px serif; color: rgb(1, 2, 3)'; outer.append(box); document.body.append(outer);
  const faults = [], vp = box.querySelector('.vp'), cs = getComputedStyle(vp), text = getComputedStyle(document.documentElement).getPropertyValue('--text').trim().toLowerCase();
  const hex = c => '#' + c.match(/[\d.]+/g).slice(0, 3).map(v => Math.round(+v).toString(16).padStart(2, '0')).join('');
  if (cs.fontSize !== '13px' || cs.lineHeight !== '18px' || hex(cs.color) !== text || cs.fontStyle !== 'normal' || cs.fontWeight !== '400' || /serif/.test(cs.fontFamily) && !/mono/.test(cs.fontFamily)) faults.push(`K1 .vp inside a foreign page computes ${cs.fontStyle} ${cs.fontWeight} ${cs.fontSize}/${cs.lineHeight} ${hex(cs.color)}, not normal 400 13px/18px ${text}`);
  let checked = 0, missing = [];
  for (const [rootSel, parts] of COMPONENTS) {
    const src = kit.querySelector(rootSel) || app.querySelector('.vp ' + rootSel); if (!src) { missing.push(rootSel); continue; }
    const val = {};
    for (const k of Object.keys(HOSTS)) { const c = src.cloneNode(true); c.querySelectorAll('[hidden]').forEach(e => e.removeAttribute('hidden')); box.querySelector(`[data-case="${k}"] [data-host]`).replaceChildren(c);
      val[k] = parts.map(p => { const el = c.matches(p) ? c : c.querySelector(p); if (!el) return null; const s = getComputedStyle(el); return Object.fromEntries(PROPS.map(x => [x, s.getPropertyValue(x)])); }); }
    parts.forEach((p, i) => { if (!val.plain[i]) { missing.push(rootSel + ' ' + p); return; } checked++;
      for (const k of Object.keys(HOSTS)) if (k !== 'plain') for (const x of PROPS) { if ((p === '.st' || p === '.sg') && x !== 'color') continue; /* a status mark is text: it takes the size and face of its line; its colour is its own */ if (val[k][i][x] !== val.plain[i][x]) faults.push(`${rootSel} ${p}: ${x} is ${val[k][i][x]} inside ${k}, ${val.plain[i][x]} on its own`); } });
  }
  outer.remove();
  return { faults, checked, missing };
});
    v31.c20 = { componentPartsChecked: c20.checked, hosts: 7, missing: c20.missing };
    for (const f of c20.faults) v31Faults.push('C20 ' + f);
    if (c20.checked < 20 || (c20.missing || []).length) v31Faults.push(`C20 the rule did not find every component (${c20.checked} parts, missing ${(c20.missing || []).join(', ') || 'none'})`);
  }
  // D64 · the deck opens clean in a real window at 411, 1440 and 3440 px wide, autoplay on: no page error, no console error,
  // nothing wider than the window
  { v31.deckLoads = {};
    for (const [w, h] of [[411, 793], [1440, 900], [3440, 1440]]) {
      const pg = await browser.newPage({ viewport: { width: w, height: h }, colorScheme: 'dark' });
      const errs = []; pg.on('pageerror', e => errs.push(e.message)); pg.on('console', m => { if (m.type() === 'error') errs.push(m.text()); });
      await pg.goto(pathToFileURL(targetPath).href); await pg.evaluate(() => document.fonts.ready); await pg.waitForTimeout(1500);
      await pg.evaluate(() => window.scrollTo(0, document.documentElement.scrollHeight / 2)); await pg.waitForTimeout(2600);
      const st = await pg.evaluate(() => ({ frames: document.querySelectorAll('[data-frame]').length, scrollW: document.documentElement.scrollWidth, innerW: innerWidth }));
      v31.deckLoads[w] = { consoleErrors: errs.length, frames: st.frames, scrollWidth: st.scrollW };
      if (errs.length) v31Faults.push(`deck at ${w}: ${errs.length} console errors (${errs[0]})`);
      if (st.scrollW > st.innerW + 1) v31Faults.push(`deck at ${w}: the page is ${st.scrollW} px wide in a ${st.innerW} px window`);
      if (st.frames < 130) v31Faults.push(`deck at ${w}: only ${st.frames} frames drawn`);
      await pg.close();
    } }
  // B · README pictures
  { const artDir = join(dir, 'readme-art'), art = {};
    for (const [name, w, h] of [['hero', 1280, 400], ['how-work-flows', 1280, null], ['network', 1280, null], ['places', 1280, 200]]) {
      const f = join(artDir, `${name}.svg`), png = join(artDir, `${name}@2x.png`);
      if (!existsSync(f)) { v31Faults.push(`B readme-art/${name}.svg is missing`); continue; }
      const svg = readFileSync(f, 'utf8'), size = Buffer.byteLength(svg);
      const root = svg.match(/<svg\b[^>]*>/)?.[0] || '', vb = (root.match(/viewBox="0 0 (\d+) (\d+)"/) || []).slice(1).map(Number);
      if (size >= 60 * 1024) v31Faults.push(`B ${name}.svg is ${(size / 1024).toFixed(1)} KB (under 60 KB required)`);
      if (/<script\b/i.test(svg) || /\son[a-z]+\s*=/i.test(svg)) v31Faults.push(`B ${name}.svg contains script`);
      if (/(href|src)\s*=\s*"(?!#)/i.test(svg) || /url\(\s*['"]?(?!#)/i.test(svg) || /@import|<image\b|<foreignObject\b|@font-face/i.test(svg)) v31Faults.push(`B ${name}.svg has an external reference, an image or a web font`);
      if (!/<title[^>]*>[^<]+<\/title>/.test(svg)) v31Faults.push(`B ${name}.svg has no <title>`);
      if (!/role="img"/.test(root) || !/aria-label(ledby)?="[^"]+"/.test(root)) v31Faults.push(`B ${name}.svg root has no role="img" with a label`);
      if (vb[0] !== w || (h && vb[1] !== h)) v31Faults.push(`B ${name}.svg is ${vb.join(' × ')}, expected ${w} × ${h || 'any'}`);
      const hexes = [...new Set((svg.match(/#[0-9a-fA-F]{6}\b/g) || []).map(x => x.toLowerCase()))], bad = hexes.filter(x => !allowedHexes.has(x));
      if (bad.length) v31Faults.push(`B ${name}.svg uses colours outside the theme roles: ${bad.join(', ')}`);
      if (/\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}|ssh-(rsa|ed25519)|SHA256:/.test(svg)) v31Faults.push(`B ${name}.svg shows an address or a host key`);
      // v3.1.1 (C21 · D71): the backdrop and every panel wider than half the canvas are #000000 (a rule line under 4 px high is not a panel)
      { const rects = [...svg.matchAll(/<rect\b[^>]*>/g)].map(m => { const a = k => (m[0].match(new RegExp(`\\b${k}="([^"]*)"`)) || [])[1]; const wv = a('width') || '0', hv = a('height') || '0'; return { w: wv.endsWith('%') ? vb[0] * parseFloat(wv) / 100 : +wv, h: hv.endsWith('%') ? vb[1] * parseFloat(hv) / 100 : +hv, fill: (a('fill') || '').toLowerCase() }; });
        const back = rects.find(r => r.w >= vb[0] && r.h >= vb[1]); if (!back || back.fill !== '#000000') v31Faults.push(`C21 ${name}.svg has no #000000 backdrop (${back ? back.fill : 'no full-size rect'})`);
        const wide = rects.filter(r => r.w > vb[0] / 2 && r.h >= 4 && r.fill !== '#000000' && r.fill !== 'none'); if (wide.length) v31Faults.push(`C21 ${name}.svg has ${wide.length} wide panel(s) that are not #000000: ${wide.map(r => `${r.w} × ${r.h} ${r.fill}`).join(', ')}`);
        // the published copy (readme/v2/art) and this source are the same bytes, so a rebuild cannot bring an old label back
        const pub = join(dir, '..', 'readme', 'v2', 'art', `${name}.svg`); if (existsSync(pub) && readFileSync(pub, 'utf8') !== svg) v31Faults.push(`C21 readme-art/${name}.svg differs from the published readme/v2/art/${name}.svg`); }
      let pngInfo = 'missing';
      if (existsSync(png)) { const b = readFileSync(png); pngInfo = `${b.readUInt32BE(16)} × ${b.readUInt32BE(20)}`; if (b.readUInt32BE(16) !== w * 2 || b.readUInt32BE(20) !== vb[1] * 2) v31Faults.push(`B ${name}@2x.png is ${pngInfo}, expected ${w * 2} × ${vb[1] * 2}`); } else v31Faults.push(`B readme-art/${name}@2x.png is missing`);
      art[name] = { svgKB: +(size / 1024).toFixed(1), viewBox: vb.join(' × '), png2x: pngInfo, sha256: createHash('sha256').update(svg).digest('hex') };
    }
    v31.readmeArt = art; }
  // C3 · the shared files are this version's own styles, helpers and sprite
  { const sh = join(dir, 'shared'), html = readFileSync(targetPath, 'utf8'), out = {};
    const styles = [...html.matchAll(/<style>([\s\S]*?)<\/style>/g)].map(m => m[1]).join('\n');   // the deck's own styles; the face is its own block (C23)
    const SV = VERSION_LABEL;
    const sprite = (html.match(/<svg hidden="" aria-hidden="true">[\s\S]*?<\/svg>/) || [''])[0];
    // C23 · the served face: one file, the site's own bytes, first in the stack on every page, the same in the deck and beside the shared sheet
    const FONT_FILE = 'SourceCodeVF-Upright.ttf.woff2', FONT_SHA = 'd95dc751b4d82141259f5c00c9838addaadd3b4eac30dd7db4a0da4921d77792';
    let FACE = '';
    { const ff = join(sh, FONT_FILE), fc = join(sh, `${SVof('font.css')}-font.css`), sha = b => createHash('sha256').update(b).digest('hex'), font = {};
      if (!existsSync(ff)) v31Faults.push(`C23 shared/${FONT_FILE} is missing`);
      else { const b = readFileSync(ff); font.copy = sha(b); if (font.copy !== FONT_SHA) v31Faults.push(`C23 shared/${FONT_FILE} is ${font.copy.slice(0, 12)}…, not the served file`);
        FACE = `@font-face { font-family: "CE Source Code Pro"; font-style: normal; font-weight: 200 900; src: url(data:font/woff2;base64,${b.toString('base64')}) format("woff2"); }`;
        const site = join(homedir(), 'dev', 'os', 'kit', 'browser', 'ui', 'static', 'fonts', FONT_FILE);
        if (existsSync(site)) { font.site = sha(readFileSync(site)); if (font.site !== font.copy) v31Faults.push('C23 the copy in shared/ is no longer the file the site serves'); } else font.site = 'not read (no checkout here)';
        const inDeck = html.match(/<style data-font>[\s\S]*?url\(data:font\/woff2;base64,([A-Za-z0-9+\/=]+)\)[\s\S]*?<\/style>/);
        if (!inDeck) v31Faults.push('C23 the deck holds no face block'); else { font.deck = sha(Buffer.from(inDeck[1], 'base64')); if (font.deck !== font.copy) v31Faults.push('C23 the face inside the deck is not the shared copy'); if (/unicode-range/.test(inDeck[0])) v31Faults.push('C23 the deck\'s face has a unicode-range (every glyph the face has must come from it)'); } }
      if (!existsSync(fc)) v31Faults.push(`C23 shared/${SVof('font.css')}-font.css is missing`);
      else { const css = readFileSync(fc, 'utf8'); out[`${SVof('font.css')}-font.css`] = sha(css); if (!/font-family:\s*"CE Source Code Pro"/.test(css) || !css.includes(`url("${FONT_FILE}")`) || /unicode-range/.test(css)) v31Faults.push(`C23 shared/${SVof('font.css')}-font.css does not declare "CE Source Code Pro" from ${FONT_FILE} without a unicode-range`); }
      const mono = styles.match(/--mono:\s*([^;]+);/); if (!mono || !/^"CE Source Code Pro"/.test(mono[1].trim())) v31Faults.push(`C23 --mono does not start with "CE Source Code Pro" (${mono && mono[1].slice(0, 60)})`);
      // what the browser really drew: the face of the text in a control, a tab, a table cell, a map node and a field
      const cdpF = await page.context().newCDPSession(page); await cdpF.send('DOM.enable'); await cdpF.send('CSS.enable'); const { root: rootF } = await cdpF.send('DOM.getDocument', { depth: 0 }); font.drawn = {};
      for (const [what, sel] of [['button', '[data-frame="K.1440"] .btn'], ['tab', '[data-frame="2.1"] .sub-tab'], ['list row', '[data-frame="2.1"] .data-row .wt-branch'], ['map node', '[data-frame="9.C-1440-new"] .am3-n .ct'], ['field', '[data-frame="K.1440"] input.inp'], ['top bar', '[data-frame="2.1"] .utb-link'], ['log row', '[data-frame="9.C-411-new"] .am-log-row .lm']]) {
        const { nodeId } = await cdpF.send('DOM.querySelector', { nodeId: rootF.nodeId, selector: sel }); if (!nodeId) { v31Faults.push(`C23 no ${what} to read the face from`); continue; }
        const { fonts } = await cdpF.send('CSS.getPlatformFontsForNode', { nodeId }); const fam = fonts.map(f => `${f.familyName}${f.isCustomFont ? '' : ' (device)'}`); font.drawn[what] = fam.join(', ') || 'no text'; if (!fonts.length) v31Faults.push(`C23 the ${what} sample holds no text to read the face from`);
        if (fonts.some(f => !f.isCustomFont || !/Source ?Code/i.test(f.familyName))) v31Faults.push(`C23 the ${what} is drawn in ${fam.join(', ')}, not only the served face`); }
      await cdpF.detach(); v31.c23Font = font; }
    for (const [file, want] of [[`${SVof('ui.css')}-ui.css`, styles], [`${SVof('icons.svg')}-icons.svg`, sprite + '\n']]) {
      const f = join(sh, file); if (!existsSync(f)) { v31Faults.push(`C3 shared/${file} is missing`); continue; }
      const got = readFileSync(f, 'utf8'); if (got !== want) v31Faults.push(`C3 shared/${file} is not what ${SV}.html holds`);
      out[file] = createHash('sha256').update(got).digest('hex');
    }
    const hf = join(sh, `${SVof('helpers.js')}-helpers.js`);
    if (!existsSync(hf)) v31Faults.push(`C3 shared/${SVof('helpers.js')}-helpers.js is missing`);
    else { const js = readFileSync(hf, 'utf8'); out[`${SVof('helpers.js')}-helpers.js`] = createHash('sha256').update(js).digest('hex');
      const body = js.slice(js.indexOf('\n', js.indexOf('(() => {')) + 1, js.lastIndexOf('  // shared exports'));
      if (!html.includes(body)) v31Faults.push(`C3 shared/${SVof('helpers.js')}-helpers.js is not the helper block of ${SV}.html, byte for byte`);
      const hp = await browser.newPage({ colorScheme: 'dark' }); const he = []; hp.on('pageerror', e => he.push(e.message));
      await hp.setContent(`<!DOCTYPE html><html><head><style>${FACE}</style><style>${readFileSync(join(sh, `${SVof('ui.css')}-ui.css`), 'utf8')}</style></head><body>${readFileSync(join(sh, `${SVof('icons.svg')}-icons.svg`), 'utf8')}<div id="t" class="vp" data-w="1440" style="width:1440px"></div><script>${js}</script></body></html>`);
      await hp.evaluate(() => document.fonts.load('12px "CE Source Code Pro"').then(() => document.fonts.ready));
      const names = await hp.evaluate(() => { const c = window.CEUI; if (!c) return null; c.DEFAULTS.working = 8; document.getElementById('t').innerHTML = c.topBar({}) + c.wbTabs('work') + c.versionRow() + c.tSelect({ id: 's', label: 'Project', options: [['All projects', 7], ['pod', 2]], value: 'All projects' }) + c.datePicker({ id: 'd', label: 'Date' }) + c.latMeter({ live: true }) + c.latStrip({}) + c.latChip({ link: 'laptop-1' }) + c.barChart({ id: 'h', caption: 'Harness chart', colHead: 'day', ticks: [0, 2, 4], gut: 76, gutN: 62, withTable: true, cols: [{ label: 'a', full: 'a' }, { label: 'b', full: 'b', today: true }], series: [{ name: 'one', cls: 's1' }, { name: 'two', cls: 's2' }], rows: [[1, 2], [2, 1]] }); c.latMount(); return Object.keys(c).length; }).catch(e => { he.push(String(e)); return null; });
      { const t = await hp.evaluate(() => { const c = window.CEUI; return c ? [c.toneCls('review'), c.toneCls('working'), c.sg('review'), c.st('review', 'in review')] : null; }); if (!t || t[0] !== 'review' || t[1] !== 'info' || !t[2].includes('t-review') || !t[3].includes('p-review') || /t-info/.test(t[3])) v31Faults.push(`C19 the shared helpers still tone review as info (${t && t[0]})`); }
      if (!names || he.length) v31Faults.push(`C3 shared/${SVof('helpers.js')}-helpers.js does not run on its own: ${he.slice(0, 2).join(' | ') || 'no window.CEUI'}`);
      out.helperExports = names; await hp.close(); }
    // C15 · D60 · carry, don't redraw: the Agent Map engine as its own file. It must be the deck's own engine, byte for byte,
    // and, loaded outside the deck with only the shared styles, sprite and helpers, lay the same fleets out to the same numbers.
    const ef = join(sh, `${SVof('agent-map.js')}-agent-map.js`);
    if (!existsSync(ef)) v31Faults.push(`C15 shared/${SVof('agent-map.js')}-agent-map.js is missing`);
    else { const js = readFileSync(ef, 'utf8'); out[`${SVof('agent-map.js')}-agent-map.js`] = createHash('sha256').update(js).digest('hex');
      const body = js.slice(js.indexOf('\n', js.indexOf('window.CEUI;')) + 1, js.lastIndexOf("  // the engine's exports")), cut = body.indexOf('  /* ====');
      if (cut < 0 || !html.includes(body.slice(0, cut)) || !html.includes(body.slice(cut))) v31Faults.push(`C15 shared/${SVof('agent-map.js')}-agent-map.js is not the engine of ${SV}.html, byte for byte`);
      if (/AM_DATA|AM_SETS|AM_STREAM|AM_LOG\b/.test(js)) v31Faults.push('C15 the engine file still names the deck\'s sample data');
      const ep = await browser.newPage({ viewport: { width: 1600, height: 1000 }, colorScheme: 'dark', reducedMotion: 'reduce' }); const ee = []; ep.on('pageerror', e => ee.push(e.message));
      await ep.setContent(`<!DOCTYPE html><html><head><style>${FACE}</style><style>${readFileSync(join(sh, `${SVof('ui.css')}-ui.css`), 'utf8')}</style></head><body>${readFileSync(join(sh, `${SVof('icons.svg')}-icons.svg`), 'utf8')}<div id="t"></div><script>${readFileSync(hf, 'utf8')}</script><script>window.CEUI.useSink(${SITE_SINK});</script><script>${js}</script></body></html>`);   // v3.2.3: the page passes its sink (spec 3.2.3 item 1)
      await ep.evaluate(() => document.fonts.load('12px "CE Source Code Pro"').then(() => document.fonts.load('700 12px "CE Source Code Pro"')).then(() => document.fonts.ready));
      const cases = [[1440, 900, 17], [411, 793, 40], [1920, 1080, 80], [768, 1024, 60], [3440, 1440, 40], [750, 665, 6]]; let same = 0;
      for (const [w, h, n] of cases) {
        const ref = await page.evaluate(([w, h, n]) => ({ want: window.devRenovation.parity(w, h, n), markup: window.devRenovation.mapMarkup(w, h, n), data: window.devRenovation.fixtures().agents[n] }), [w, h, n]);
        const got = await ep.evaluate(({ markup, data, sig }) => { const A = window.CEAM; if (!A) return null; A.amMeasure(); const t = document.getElementById('t'); t.innerHTML = markup;
          const el = t.querySelector('.am3[data-am3]'), cfg = JSON.parse(el.dataset.am3); cfg.data = data; const a = new A.AgentMap(el, cfg), r1 = v => Math.round(v * 10) / 10;
          const from = a.vis(sig[0]), to = a.vis(sig[1]), pts = from && to && from !== to ? a.route(from, to) : null;
          return { layout: a.L.tpl, detail: a.L.d, folded: [...a.auto].sort(), mapHeight: Math.ceil(a.L.h * a.zoom), boxes: Object.fromEntries([[a.M.dir.id, a.L.hub], ...a.L.items.map(i => [i.n.id, i])].map(([id, b]) => [id, [r1(b.x), r1(b.y), r1(b.w), r1(b.h)]])), path: pts ? pts.map(p => [r1(p[0]), r1(p[1])]) : null, durationMs: pts ? A.amPacketMs(A.amPolyLen(pts)) : 0, nodes: el.querySelectorAll('.am3-n').length }; }, { markup: ref.markup, data: ref.data, sig: ref.want.signal.event.split(' → ') });
        const w0 = ref.want, pick = { layout: w0.layout, detail: w0.detail, folded: w0.folded, mapHeight: w0.mapHeight, boxes: w0.boxes, path: w0.signal.path, durationMs: w0.signal.durationMs };
        if (!got) { v31Faults.push(`C15 shared/${SVof('agent-map.js')}-agent-map.js sets no window.CEAM`); break; }
        const { nodes, ...g } = got;
        if (JSON.stringify(g) !== JSON.stringify(pick)) v31Faults.push(`C15 the engine file lays ${n} agents out differently at ${w} × ${h} outside the deck (${g.layout}/${g.detail}, height ${g.mapHeight}, ${Object.keys(g.boxes).length} boxes; the deck ${pick.layout}/${pick.detail}, ${pick.mapHeight}, ${Object.keys(pick.boxes).length})`); else same++;
        if (nodes !== Object.keys(pick.boxes).length) v31Faults.push(`C15 the engine file drew ${nodes} nodes for ${Object.keys(pick.boxes).length} boxes at ${w} × ${h}`);
      }
      if (ee.length) v31Faults.push(`C15 shared/${SVof('agent-map.js')}-agent-map.js does not run on its own: ${ee.slice(0, 2).join(' | ')}`);
      out.engineSameNumbersOutsideTheDeck = `${same} of ${cases.length} fleets`; await ep.close(); }
    v31.shared = out; }

  // ---- v3.1.1 rules (DESIGNER-SPEC-3.1.1 C25–C30). Added to the rules above; none of those is relaxed. ----------------------
  { if (capture) await mkdir(outDir, { recursive: true });
    const a = await alignmentCheck(browser, targetPath, { shotPath: capture ? join(outDir, 'alignment-calibration.png') : null }); if (capture) summary.captures.push(join(outDir, 'alignment-calibration.png'));
    // C25 · D73: every custom component, every state, mouse and touch: ink centres within 0.5 px of the control's centre line
    for (const f of a.faults) v31Faults.push(`C25 ${f}`);
    v31.c25 = { ...a.counts, perComponent: Object.fromEntries(a.table.map(t => [`${t.component} · ${t.pointer}`, `${t.controls} controls · max ${t.maxOffsetPx} px${t.worst ? ` (${t.worst})` : ''} · states: ${t.states}`])) };
    v31.c25Calibration = Object.fromEntries(a.calibration.map(c => [c.label, `model ${c.model} · pixels ${c.pixels} · ink ${c.inkHeight} px in ${c.rows} rows`]));
    v31.c26GlyphPixels = Object.fromEntries(a.glyphSizes.map(g => [`${g.glyph} at ${g.textPx} px`, `${g.glyphRows} px beside capitals of ${g.capitalRows} px`])); }
  { const r = await page.evaluate(() => {
      const faults = [], out = {}, fidOf = el => el.closest('[data-frame]')?.dataset.frame || '?', hex = c => { const m = c.match(/[\d.]+/g).map(Number); return '#' + m.slice(0, 3).map(v => Math.round(v).toString(16).padStart(2, '0')).join(''); };
      const root = getComputedStyle(document.documentElement), tok = n => root.getPropertyValue(n).trim().toLowerCase();
      // C26 · D74 · one table of shapes: each is as tall as the capitals (the box is 1cap; the shape fills it), and no two are the same
      const syms = [...document.querySelectorAll('symbol[id^="sg-"]')].map(s => ({ name: s.id.slice(3), d: s.querySelector('path').getAttribute('d') }));
      const NS = 'http://www.w3.org/2000/svg', probe = document.createElementNS(NS, 'svg'); probe.setAttribute('viewBox', '0 0 10 10'); probe.style.cssText = 'position:absolute;left:-999px;width:100px;height:100px'; document.body.append(probe);
      out.glyphs = {};
      for (const s of syms) { const p = document.createElementNS(NS, 'path'); p.setAttribute('d', s.d); probe.append(p); const b = p.getBBox(); p.remove(); out.glyphs[s.name] = `ink ${b.height.toFixed(1)} of 10 high, ${b.width.toFixed(1)} wide`;
        if (s.name !== 'neutral' && (b.height < 9 || b.height > 10.05)) faults.push(`C26 the ${s.name} shape fills ${b.height.toFixed(1)} of the 10-high cap box (0.9–1.1 of the cap height expected)`);
        if (Math.abs(b.y + b.height / 2 - 5) > 0.15) faults.push(`C26 the ${s.name} shape is not centred in its box (${(b.y + b.height / 2).toFixed(2)} of 10)`);
        if (!tok(`--sg-${s.name}`).includes(encodeURI(s.d).slice(0, 12).replace(/%20/g, ' ')) && !tok(`--sg-${s.name}`).includes(s.d.slice(0, 12).toLowerCase())) faults.push(`C26 --sg-${s.name} is not the sprite's ${s.name} shape`); }
      probe.remove();
      for (let i = 0; i < syms.length; i++) for (let j = i + 1; j < syms.length; j++) if (syms[i].d === syms[j].d) faults.push(`C26 ${syms[i].name} and ${syms[j].name} share one glyph`);
      // v3.2.3 (item 3): the CLI mark (behind) is parked in #669 and gone from the sprite; it must not come back
      for (const need of ['ok', 'danger', 'warn', 'review', 'info', 'working', 'neutral', 'queued', 'loading', 'absent', 'unknown']) if (!syms.some(s => s.name === need)) faults.push(`C26 no shape for ${need}`);
      if (syms.some(s => s.name === 'behind')) faults.push('C26 the parked CLI mark (behind) is still in the sprite');
      const caps = new Map(), capOf = cs => { const k = `${cs.fontStyle} ${cs.fontWeight} ${cs.fontFamily}`; if (!caps.has(k)) { const c = document.createElement('canvas').getContext('2d'); c.font = `${cs.fontStyle} ${cs.fontWeight} 200px ${cs.fontFamily}`; caps.set(k, c.measureText('H').actualBoundingBoxAscent / 200); } return caps.get(k) * parseFloat(cs.fontSize); };
      let n = 0; const sizes = {}, use = {};
      for (const g of document.querySelectorAll('#app .vp .sg')) { if (!g.getClientRects().length) continue; n++; const cs = getComputedStyle(g), z = g.currentCSSZoom || 1 /* a large screen's map is drawn zoomed: measure in its own pixels */, r0 = g.getBoundingClientRect(), r = { height: r0.height / z, width: r0.width / z }, cap = capOf(cs), fs = parseFloat(cs.fontSize), name = [...g.classList].find(c => c.startsWith('g-'))?.slice(2);
        sizes[cs.fontSize] = (sizes[cs.fontSize] || 0) + 1;
        if (!name || !syms.some(s => s.name === name)) { faults.push(`${fidOf(g)}: C26 a glyph without a shape (${g.className})`); continue; }
        if (g.textContent.trim()) faults.push(`${fidOf(g)}: C26 a glyph still holds the character “${g.textContent.trim()}”`);
        if (r.height / cap < 0.9 || r.height / cap > 1.1) faults.push(`${fidOf(g)}: C26 the ${name} glyph is ${r.height.toFixed(2)} px high beside a cap height of ${cap.toFixed(2)} px (${(r.height / cap).toFixed(2)})`);
        const slot = g.classList.contains('is-ch') ? null : 1.1 * fs; if (slot && Math.abs(r.width - slot) > 0.6) faults.push(`${fidOf(g)}: C26 the ${name} glyph's slot is ${r.width.toFixed(1)} px, not 1.1em (${slot.toFixed(1)})`);
        // one glyph, one state: the tone a glyph is drawn in never changes from place to place
        const st = g.closest('.st, .badge'), tone = [...g.classList].find(c => /^t-/.test(c))?.slice(2) || (st && [...st.classList].find(c => /^p-/.test(c))?.slice(2)); if (tone) (use[name] ||= new Set()).add(tone === 'working' ? 'info' : tone); }
      out.glyphsMeasured = n; out.glyphTextSizes = sizes; out.glyphTones = Object.fromEntries(Object.entries(use).map(([k, v]) => [k, [...v].sort().join(', ')]));
      for (const [k, v] of Object.entries(use)) { const t = [...v].filter(x => !(k === 'queued' && x === 'neutral')); if (new Set(t).size > 1) faults.push(`C26 the ${k} glyph is used for more than one state tone: ${t.join(', ')}`); }
      if (use.review && [...use.review].some(t => t !== 'review')) faults.push('C26 the review glyph is used outside review'); if (use.info && [...use.info].some(t => t !== 'info')) faults.push('C26 the info glyph is used outside info');
      // C27 · D75: plain words. "to land" is gone; a branch is "not merged" (outline merge icon, --info) or "merged" (filled icon)
      const app = document.getElementById('app'), tw = document.createTreeWalker(app, NodeFilter.SHOW_TEXT); let land = 0, unmerged = 0;
      for (let t = tw.nextNode(); t; t = tw.nextNode()) if (/\bto land\b/i.test(t.textContent) && t.parentElement.closest('.vp')) { land++; faults.push(`${fidOf(t.parentElement)}: C27 the words “to land” are still shown`); }
      for (const el of document.querySelectorAll('#app .vp .git-sym.is-unmerged')) { unmerged++; if (!/not merged/.test(el.textContent)) faults.push(`${fidOf(el)}: C27 an unmerged mark does not say “not merged”`); if (!el.querySelector('use[href="#ic-merge"]')) faults.push(`${fidOf(el)}: C27 “not merged” lacks the outline merge icon`); if (hex(getComputedStyle(el).color) !== tok('--info')) faults.push(`${fidOf(el)}: C27 “not merged” is ${hex(getComputedStyle(el).color)}, not --info`); }
      if (!unmerged) faults.push('C27 no “not merged” mark is drawn'); if (![...document.querySelectorAll('#app .vp .git-sym')].some(e => /^merged$/.test(e.textContent.trim()) && e.querySelector('use[href="#ic-merged"]'))) faults.push('C27 “merged” lacks the filled merge icon');
      if (/most to land first/.test(app.textContent) || !/most unmerged commits first/.test(app.textContent)) faults.push('C27 the Sleeping work sort note still says “to land”');
      out.c27 = { toLand: land, notMerged: unmerged };
      // C29 · kit gaps: the empty-state icon is 20 px, the contact icon exists, the badge note says what a badge holds
      // v3.2 (H3): the 20 px belongs to the empty state's own mark (.empty > .ic, .empty > .eg > .ic). An icon inside a button that sits
      // in the empty state is the button's, and is checked by the H3 rule below against the same button outside any empty state.
      let ei = 0; for (const ic of document.querySelectorAll('#app .vp .empty > .ic, #app .vp .empty > .eg > .ic')) { if (!ic.getClientRects().length) continue; ei++; const r = ic.getBoundingClientRect(); if (Math.abs(r.width - 20) > 0.1 || Math.abs(r.height - 20) > 0.1) faults.push(`${fidOf(ic)}: C29 an empty-state icon is ${r.width} × ${r.height}, not 20 × 20`); }
      { const h = document.createElement('div'); h.className = 'vp'; h.innerHTML = '<div class="empty"><svg class="ic" viewBox="0 0 16 16"><use href="#ic-contact"/></svg></div>'; h.style.cssText = 'position:absolute;left:-999px'; document.body.append(h); const r = h.querySelector('.ic').getBoundingClientRect(); if (r.width !== 20 || r.height !== 20) faults.push(`C29 an icon placed straight in an empty state is ${r.width} × ${r.height}, not 20 × 20`); h.remove(); }
      if (!ei) faults.push('C29 no empty-state icon to measure');
      const contact = document.querySelector('symbol#ic-contact'); if (!contact) faults.push('C29 the contact icon is missing from the sprite'); else if (contact.getAttribute('viewBox') !== '0 0 16 16') faults.push('C29 the contact icon is not on the 16 px grid');
      if (!document.querySelector('symbol#ic-card')) faults.push('C29 the payment card icon is gone');
      if (!document.querySelector('[data-frame="K.1440"] use[href="#ic-contact"]')) faults.push('C29 the kit does not show the contact icon');
      if (!/A badge holds the state only/.test(document.querySelector('[data-frame="K.1440"]')?.textContent || '')) faults.push('C29 the kit\'s badge note does not say what a badge holds');
      out.c29 = { emptyStateIcons: ei };
      // C30 · #667 (Queue and holds panel): the detail behind the Dashboard's "paused" and "queued" numbers; no count of its own
      out.c30 = { queueFrames: {}, healthFrames: {} };
      for (const id of ['2.Q-1440', '2.Q-750', '2.Q-411', '2.Q-empty']) { const f = document.querySelector(`[data-frame="${id}"]`); if (!f) { faults.push(`C30 frame ${id} is missing`); continue; }
        const vp = f.querySelector('.vp'), panel = vp.querySelector('[data-queue-holds]'), empty = id === '2.Q-empty'; if (!panel) { faults.push(`${id}: C30 no queue and holds panel`); continue; }
        const flow = vp.querySelector('section[aria-label="Flow"]'); if (panel.previousElementSibling !== flow) faults.push(`${id}: C30 the panel does not sit directly under Flow`);
        if (panel.querySelector('.panel-hd .hd-n') || /\d/.test(panel.querySelector('.panel-hd .hd-l').textContent)) faults.push(`${id}: C30 the panel's heading carries a count (the numbers above are the count, D49)`);
        const ctls = [...vp.querySelectorAll('[data-qh-toggle]')], num = sel => +(vp.querySelector(sel)?.textContent.trim() ?? NaN);
        const paused = num('.look-grid > :last-child .ln'), queued = num('.funnel-stages > :nth-child(2) .fn'), grp = name => { const heads = [...panel.querySelectorAll('.qh-grp')], h = heads.find(x => x.querySelector('b').textContent === name); if (!h) return 0; let c = 0; for (let e = h.nextElementSibling; e && e.classList.contains('qh-row'); e = e.nextElementSibling) c++; return c; };
        const kp = vp.querySelector('.kpi-strip').textContent; if (!new RegExp(`(^|\\D)${queued} queued`).test(kp) || !new RegExp(`(^|\\D)${paused} paused`).test(kp)) faults.push(`${id}: C30 the numbers above the Flow panel do not say ${queued} queued and ${paused} paused`);
        if (empty) { if (ctls.length || paused || queued || !panel.querySelector('.empty')) faults.push(`${id}: C30 with nothing held the numbers are 0 and plain, and the panel says so (${ctls.length} controls, ${paused}, ${queued})`); }
        else { if (ctls.length !== 2 || ctls.some(c => c.getAttribute('aria-expanded') !== 'true' || c.getAttribute('aria-controls') !== 'queue-holds' || c.tagName !== 'BUTTON')) faults.push(`${id}: C30 the two numbers are not the open controls of the panel`);
          if (grp('Paused') !== paused || grp('Queued') !== queued) faults.push(`${id}: C30 the panel lists ${grp('Paused')} paused and ${grp('Queued')} queued; the numbers say ${paused} and ${queued}`);
          const pr = panel.getBoundingClientRect(); for (const row of panel.querySelectorAll('.qh-row:not(.qh-head)')) { const cells = [...row.children]; if (cells.length !== 5 || cells.some(c => !c.textContent.trim())) { faults.push(`${id}: C30 a row lacks one of order, work, holder, reason, date`); break; } if (cells.some(c => c.getBoundingClientRect().right > pr.right + 0.5 || c.scrollWidth > c.clientWidth + 1)) { faults.push(`${id}: C30 a row's text leaves the panel`); break; } } }
        out.c30.queueFrames[id] = empty ? 'empty state' : `${paused} paused · ${queued} queued · ${panel.querySelectorAll('.qh-row:not(.qh-head)').length} rows`; }
      for (const b of document.querySelectorAll('#app .vp [data-qh-toggle]')) if (!b.closest('.vp').querySelector('[data-queue-holds]') && b.getAttribute('aria-expanded') !== 'false') faults.push(`${fidOf(b)}: C30 a closed panel's control says it is open`);
      // C30 · #669 (Seat health badges): a mark in the warn tone, in the detail row beside the state, never in the title row, on a Director or Lead
      // v3.2.3 (the lead's ruling): the CLI-version mark is parked in #669; the absence mark is the only one, and no frame draws another
      const WORDS = { absent: 'Recorded running · tab absent' };
      for (const x of document.querySelectorAll('#app .g-behind, #app .sg-behind, #app [data-health="cli"], #app [data-sg="behind"]')) faults.push(`${fidOf(x)}: C30 the parked CLI mark is drawn`);
      if (/CLI older/.test(document.getElementById('app').textContent)) faults.push('C30 a frame still says CLI older');
      for (const hb of document.querySelectorAll('#app .vp .hb')) { const fid = fidOf(hb), node = hb.closest('.am3-n'), words = WORDS[hb.dataset.health];
        if (!words || hb.getAttribute('aria-label') !== words || hb.getAttribute('role') !== 'img') faults.push(`${fid}: C30 a health mark does not name itself in full`);
        if (hb.dataset.health !== 'absent' || !hb.querySelector('.sg.g-absent')) faults.push(`${fid}: C30 a health mark is not the absence mark with its own glyph (${hb.dataset.health})`);
        /* while an agent is selected, the nodes outside its line are dimmed as a whole, their marks with them */ const dim = node && node.closest('.am3.has-focus') && !node.matches('.is-sel, .is-rel');
        if (!dim && hex(getComputedStyle(hb).color) !== tok('--warn')) faults.push(`${fid}: C30 a health mark is ${hex(getComputedStyle(hb).color)}, not --warn`);
        if (hb.closest('.r1, .hn')) faults.push(`${fid}: C30 a health mark rides the title row`);
        if (node) { const row = hb.closest('.r2, .hs'), rr = row?.getBoundingClientRect(), hr = hb.getBoundingClientRect(); if (!row) faults.push(`${fid}: C30 a health mark is outside the node's detail row`); else if (hr.right > rr.right + 0.5 || hr.top > rr.top + 15 || !hr.width) faults.push(`${fid}: C30 the health mark on ${node.dataset.id} is cut off`);
          if (!/^(director|ld-)/.test(node.dataset.id)) faults.push(`${fid}: C30 a health mark on ${node.dataset.id}, which is neither the Director nor a Lead`); if (!node.getAttribute('aria-label').includes(words)) faults.push(`${fid}: C30 the node's name does not say “${words}”`); } }
      for (const id of ['9.H-1440', '9.H-411', '9.H-411-sheet']) { const f = document.querySelector(`[data-frame="${id}"]`); if (!f) { faults.push(`C30 frame ${id} is missing`); continue; }
        const on = [...f.querySelectorAll('.am3-n .hb')].map(h => `${h.closest('.am3-n').dataset.id}: ${h.dataset.health}`); out.c30.healthFrames[id] = on.join(' · ');
        if (on.join(' · ') !== 'ld-pod: absent') faults.push(`${id}: C30 the one unhealthy seat (ld-pod, tab absent) is not the one marked (${on.join(', ') || 'none'})`);
        const drw = f.querySelector('[data-am-drawer]'); if (id !== '9.H-411' && (!drw || ![...drw.querySelectorAll('dt')].some(d => d.textContent === 'Seat health') || !Object.values(WORDS).some(w => drw.textContent.includes(w)))) faults.push(`${id}: C30 the agent detail does not spell the seat's health out`);
        const lg = f.querySelector('.am-legend'), lgMarks = lg ? [...lg.querySelectorAll('dt')].find(d => d.textContent === 'Seat health')?.nextElementSibling?.querySelectorAll('.sg') : null;
        if (!lg || !lg.querySelector('.sg.g-absent') || !lgMarks || lgMarks.length !== 1) faults.push(`${id}: C30 the legend does not explain the absence mark, and only it (${lgMarks ? lgMarks.length : 0} marks)`); }
      return { faults, out };
    });
    v31Faults.push(...r.faults); Object.assign(v31, { c26: { shapes: r.out.glyphs, measured: r.out.glyphsMeasured, textSizes: r.out.glyphTextSizes, tones: r.out.glyphTones }, c27: r.out.c27, c29: r.out.c29, c30: r.out.c30 });
    // C30: either number opens and closes the one panel
    { const f = page.locator('[data-frame="2.1"]'), t = f.locator('[data-qh-toggle]'); await t.first().scrollIntoViewIfNeeded(); await t.first().click(); const open1 = await f.locator('[data-queue-holds]').count(), ex = await t.evaluateAll(els => els.map(e => e.getAttribute('aria-expanded')).join());
      await t.last().click(); const open2 = await f.locator('[data-queue-holds]').count();
      if (open1 !== 1 || ex !== 'true,true' || open2 !== 0) v31Faults.push(`C30 the paused and queued numbers do not open and close the one panel (${open1}, ${ex}, ${open2})`); } }
  assert.deepEqual(v31Faults, [], `v3.1 and v3.1.1 violations (${v31Faults.length}):\n${v31Faults.slice(0, 140).join('\n')}`);
  summary.v31 = v31;

  // ==========================================================================
  // v3.2 · Spec 3.2: A–F, G1–G4, H1, H3, I1–I11
  // ==========================================================================
  const v32Faults = [], v32 = {};
  { const r = await page.evaluate(() => {
      const faults = [], out = {};
      const F = id => document.querySelector(`[data-frame="${id}"]`), fidOf = e => e.closest('[data-frame]')?.dataset.frame || '?';
      const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
      const hex = c => { const m = String(c).match(/\d+(\.\d+)?/g); return m ? '#' + m.slice(0, 3).map(x => Math.round(+x).toString(16).padStart(2, '0')).join('') : c; };
      const root = document.querySelector('#app .vp');
      const tok = n => { const d = document.createElement('i'); d.style.color = `var(${n})`; root.append(d); const c = hex(getComputedStyle(d).color); d.remove(); return c; };
      const need = (id, what) => { const f = F(id); if (!f) faults.push(`${what} frame ${id} is missing`); return f; };
      const Wof = e => +e.closest('.vp').dataset.w, isTouch = e => e.closest('.vp').hasAttribute('data-touch');
      const R = e => e.getBoundingClientRect();
      const mins = s => { let m = 0; for (const [, n, u] of String(s).matchAll(/(\d+)\s*(h|m)/g)) m += u === 'h' ? +n * 60 : +n; return m; };
      const all = (sel, scope = document) => [...scope.querySelectorAll(sel)];
      const inVp = sel => all(`#app .vp ${sel}`);

      // ---- A · Needs you: a count in the top bar, a list of every open card and every Plan so far post not opened ----------
      { for (const id of ['1.N-1440', '1.N-411', '1.N-750', '1.N-zero', '1.N-posts', '1.N-many']) need(id, 'A');
        let bars = 0, lists = 0;
        for (const vp of all('#app .vp')) { const fid = fidOf(vp), bar = vp.querySelector('.utb'); if (!bar) continue;
          const tg = bar.querySelectorAll('.utb-inbox[data-inbox-toggle]'); if (tg.length !== 1) { faults.push(`${fid}: A the top bar has ${tg.length} Needs you buttons, not one`); continue; } bars++;
          const b = tg[0], n = +b.dataset.inboxCount, num = b.querySelector('.utb-inbox-n'), shown = num ? num.textContent.trim() : '', lab = b.getAttribute('aria-label') || '';
          if (n > 0 && shown !== String(n)) faults.push(`${fid}: A the bar says “${shown}” for a count of ${n}`);
          if (n === 0 && (num || !/nothing/.test(lab))) faults.push(`${fid}: A a count of nothing still shows a number in the bar`);
          if (!/^Needs you: /.test(lab)) faults.push(`${fid}: A the Needs you button has no name that says what it counts`);
          const m = lab.match(/(\d+) cards?, (\d+) posts?/); if (n > 0 && (!m || +m[1] + +m[2] !== n)) faults.push(`${fid}: A the button's name (“${lab}”) does not add up to ${n}`);
          // the bar's glyph is the "waiting on j3w1" one only while a card is open; posts alone carry no warning
          if (m && (+m[1] > 0) !== !!b.querySelector('.sg.g-warn')) faults.push(`${fid}: A the warning glyph in the bar does not follow open cards (${m[1]} cards)`);
          // the Dashboard's "Needs you" figure is this count
          const kpi = vp.querySelector('[data-needs-you]'); if (kpi && +kpi.dataset.needsYou !== n) faults.push(`${fid}: A the Dashboard says ${kpi.dataset.needsYou} and the bar ${n}`);
          if (kpi && !kpi.textContent.includes(String(n))) faults.push(`${fid}: A the Dashboard figure does not show ${n}`);
          const box = vp.querySelector('[data-inbox]'); if (b.getAttribute('aria-expanded') !== String(!!box)) faults.push(`${fid}: A aria-expanded does not say whether the list is open`);
          if (!box) continue; lists++;
          if (box.getAttribute('role') !== 'dialog' || !box.getAttribute('aria-label') || b.getAttribute('aria-controls') !== box.id) faults.push(`${fid}: A the list is not a named dialog the button controls`);
          const rows = all('[data-inbox-row]', box), kinds = rows.map(x => x.dataset.inboxRow);
          if (rows.length !== n) faults.push(`${fid}: A the list holds ${rows.length} rows for a count of ${n}`);
          if (box.querySelector('.inbox-hd .hd-n')?.textContent.trim() !== String(n)) faults.push(`${fid}: A the list's heading does not say ${n}`);
          if (kinds.join().includes('post,card')) faults.push(`${fid}: A a post is listed before a card`);
          if (m && (kinds.filter(k => k === 'card').length !== +m[1] || kinds.filter(k => k === 'post').length !== +m[2])) faults.push(`${fid}: A the rows are not ${m[1]} cards and ${m[2]} posts`);
          for (const row of rows) { const t = row.querySelector('.lrow-t')?.textContent.trim().slice(0, 30);
            if (!row.matches('a.lrow[href^="#/"]')) faults.push(`${fid}: A the row “${t}” is not one link to its item`);
            if (!row.querySelector('.lrow-ic svg')) faults.push(`${fid}: A the row “${t}” has no icon`);
            if (!/\S/.test(row.querySelector('.lrow-m')?.textContent || '')) faults.push(`${fid}: A the row “${t}” does not name its plan`);
            if (!/\d/.test(row.querySelector('.inbox-age')?.textContent || '')) faults.push(`${fid}: A the row “${t}” has no age`); }
          if (n === 0 && (!box.querySelector('.empty') || rows.length)) faults.push(`${fid}: A the empty list has no zero state`);
          if (n > 0 && box.querySelector('.empty')) faults.push(`${fid}: A a list with rows also shows the zero state`);
          const br = R(box), vr = R(vp); if (br.left < vr.left - 0.5 || br.right > vr.right + 0.5 || br.bottom > vr.bottom + 0.5) faults.push(`${fid}: A the list leaves the screen`);
          const body = box.querySelector('.inbox-body'); if (fid === '1.N-many' && !(body.scrollHeight > body.clientHeight + 1)) faults.push(`${fid}: A a long list does not scroll inside its own box`); }
        // on the Fold cover the place switcher gives its word up for the count (agreed), and nothing in the bar overflows
        for (const vp of all('#app .vp')) { const w = +vp.dataset.w, pn = vp.querySelector('.utb .utb-place-n'); if (!pn || w >= 600) continue; if (vis(pn)) faults.push(`${fidOf(vp)}: A on the cover the page switcher still shows its word beside the count`); if (!vis(pn.parentElement) || !/^Page: \S+/.test(pn.parentElement.getAttribute('aria-label') || '')) faults.push(`${fidOf(vp)}: A on the cover the page switcher is gone or has no name`); }
        out.a = { topBarsWithCount: bars, listsOpen: lists }; }

      // ---- B · routes, fallbacks, silence on the Agent Map ------------------------------------------------------------------
      { const INFO = tok('--info'), WARN = tok('--warn'), SILENT = window.CEUI?.AM_SILENT_MIN ?? window.CEAM?.AM_SILENT_MIN ?? 10; let nodes = 0, marks = 0;
        for (const n of inVp('.am3 .am3-n')) { if (!vis(n)) continue; nodes++; const lab = n.getAttribute('aria-label') || '';
          // every agent says model · effort: on the node where there is room, always in its name
          if (!/^more:/.test(n.dataset.id || '') && !n.matches('.is-fold, .am3-more') && !/ · [a-z0-9.-]+ · (low|med|medium|high|xhigh|max)\b/.test(lab)) faults.push(`${fidOf(n)}: B the node ${n.dataset.id} does not say its model · effort (“${lab.slice(0, 80)}”)`); }
        for (const m of inVp('[data-route-mark]')) { if (!vis(m)) continue; marks++; const fid = fidOf(m), k = m.dataset.routeMark, node = m.closest('.am3-n'), dim = node && node.closest('.am3.has-focus') && !node.matches('.is-sel, .is-rel'), col = hex(getComputedStyle(m).color), named = m.hasAttribute('aria-label'), lab = m.getAttribute('aria-label') || m.textContent.trim();
          if (!['fallback', 'silent'].includes(k)) { faults.push(`${fid}: B an unknown route mark “${k}”`); continue; }
          if (!m.querySelector(`.sg.g-${k}`)) faults.push(`${fid}: B the ${k} mark has no glyph of its own`);
          if (!dim && col !== (k === 'fallback' ? INFO : WARN)) faults.push(`${fid}: B the ${k} mark is ${col}, not the ${k === 'fallback' ? 'info' : 'warning'} role`);
          if (!lab || (named && m.dataset.tip !== lab)) faults.push(`${fid}: B the ${k} mark's tooltip and name differ`);
          if (!named && !m.closest('[data-am-drawer], .am-legend')) faults.push(`${fid}: B a ${k} mark outside the agent detail has no name of its own`);
          if (k === 'fallback' && named && !/asked for .+, runs on .+\. .+/.test(lab)) faults.push(`${fid}: B the fallback mark does not say what was asked for, what runs, and why (“${lab}”)`);
          if (k === 'silent') { const mm = lab.match(/(\d+) ?m/); if (!mm || +mm[1] < SILENT) faults.push(`${fid}: B a silent mark under ${SILENT} minutes (“${lab}”)`);
            if (node && !/\bworking\b/.test(node.getAttribute('aria-label'))) faults.push(`${fid}: B a silent mark on an agent that is not working`); }
          if (node && !node.getAttribute('aria-label').includes(k)) faults.push(`${fid}: B the node's name does not say “${k}”`); }
        for (const id of ['9.R-1440', '9.R-411', '9.R-411-sheet', '9.R-750']) { const f = need(id, 'B'); if (!f) continue;
          const on = all('.am3-n [data-route-mark]', f).filter(vis).map(m => `${m.closest('.am3-n').dataset.id}: ${m.dataset.routeMark}`);
          if (!on.includes('des-ren: silent')) faults.push(`${id}: B the silent agent is not marked on the map (${on.join(', ') || 'none'})`);
          if (id !== '9.R-411' && id !== '9.R-411-sheet' && !on.includes('wk-750b: fallback')) faults.push(`${id}: B the fallback agent is not marked on the map (${on.join(', ') || 'none'})`);
          const sum = f.querySelector('[data-am-silent]'); if (!sum || !/1 silent/.test(sum.textContent)) faults.push(`${id}: B the summary does not count the silent agent`);
          const lg = f.querySelector('.am-legend'); if (lg && (!lg.querySelector('.sg.g-fallback') || !lg.querySelector('.sg.g-silent'))) faults.push(`${id}: B the legend does not explain the two marks`);
          const drw = f.querySelector('[data-am-drawer]'); if (id !== '9.R-411') { if (!drw) { faults.push(`${id}: B no agent detail is open`); continue; }
            const dts = all('dt', drw).map(d => d.textContent.trim()); if (!dts.includes('Route')) faults.push(`${id}: B the agent detail has no Route line (${dts.join(', ')})`);
            if (!/[a-z0-9.-]+ · (low|med|high|xhigh|max)/.test(drw.textContent)) faults.push(`${id}: B the agent detail does not say model · effort`);
            const sel = f.querySelector('.am3-n.is-sel')?.dataset.id;
            if (sel === 'wk-750b' && (!drw.querySelector('[data-route-asked]') || !/\S/.test(drw.querySelector('[data-route-reason]')?.textContent || ''))) faults.push(`${id}: B the detail of a fallback agent does not say what was asked for and why`);
            if (sel === 'des-ren' && !drw.querySelector('[data-route-mark="silent"]')) faults.push(`${id}: B the detail of a silent agent does not say so`); } }
        out.b = { nodesNamedWithRoute: nodes, routeMarks: marks, silentFromMinutes: SILENT }; }

      // ---- C · since you last looked -------------------------------------------------------------------------------------------
      { let strips = 0;
        for (const s of inVp('[data-since]')) { strips++; const fid = fidOf(s), items = all('[data-since-item]', s);
          if (!items.length) faults.push(`${fid}: C the strip is shown with nothing in it`);
          if (!/Since you last looked, at \d\d:\d\d/.test(s.getAttribute('aria-label') || '')) faults.push(`${fid}: C the strip does not say since when`);
          for (const it of items) { if (!it.matches('a[href^="#/"]')) faults.push(`${fid}: C “${it.textContent.trim()}” is not a link`); if (!(+it.querySelector('b')?.textContent > 0)) faults.push(`${fid}: C an item with nothing to count`); if (!it.querySelector('.sg')) faults.push(`${fid}: C an item without its glyph`); }
          if (Wof(s) < 600) { const tops = new Set(items.filter(vis).map(i => Math.round(R(i).top))); if (tops.size > 1 || R(s).height > 46.5) faults.push(`${fid}: C on the cover the strip takes more than one line (${R(s).height.toFixed(0)} px)`);
            if (s.scrollWidth > s.clientWidth + 1) faults.push(`${fid}: C on the cover the strip is cut (${s.scrollWidth} in ${s.clientWidth})`); } }
        for (const id of ['2.S-none', '2.S-none-411']) { const f = need(id, 'C'); if (f && f.querySelector('[data-since]')) faults.push(`${id}: C the strip is shown though nothing changed`); if (f && !f.querySelector('[data-needs-you]')) faults.push(`${id}: C the frame is not the Dashboard`); }
        out.c = { strips }; }

      // ---- D · quota run-out forecast ----------------------------------------------------------------------------------------------
      { let gauges = 0, warns = 0;
        for (const g of inVp('.gauge-bar[data-fc]')) { gauges++; const fid = fidOf(g), p = g.dataset.fc, fill = g.querySelector('.gauge-fill'), fc = g.querySelector('.gauge-fc'), to = +g.dataset.fcTo, line = g.closest('.gauge-card, .panel, section')?.querySelector(`[data-fc-line="${p}"]`);
          if (!fc || !fill) { faults.push(`${fid}: D the ${p} gauge has no projection`); continue; }
          const used = parseFloat(fill.style.width), l = parseFloat(fc.style.left), w = parseFloat(fc.style.width), cs = getComputedStyle(fc);
          if (Math.abs(l - used) > 0.5) faults.push(`${fid}: D the ${p} projection does not start where the fill ends (${l} vs ${used})`);
          if (Math.abs(l + w - Math.min(100, to)) > 0.5) faults.push(`${fid}: D the ${p} projection ends at ${l + w}%, not ${Math.min(100, to)}%`);
          if (cs.borderTopStyle !== 'dashed' || !(R(fc).width > 0)) faults.push(`${fid}: D the ${p} projection is not a dashed line`);
          if (!line) { faults.push(`${fid}: D the ${p} gauge has no forecast sentence beside its reset`); continue; }
          if (!/at this rate/.test(line.textContent) || !/resets/.test(line.textContent)) faults.push(`${fid}: D the ${p} forecast does not sit with the reset time (“${line.textContent.trim()}”)`);
          const outBefore = to >= 100, warn = line.querySelector('[data-fc-warn]');
          if (outBefore !== !!warn) faults.push(`${fid}: D ${p} ${outBefore ? 'runs out before its reset and carries no warning' : 'lasts to its reset and carries a warning'}`);
          if (warn) { warns++; if (!warn.querySelector('.sg.g-warn') || !/runs out [A-Z][a-z]{2} \d\d:\d\d/.test(warn.textContent)) faults.push(`${fid}: D the ${p} warning lacks its glyph or the day and hour`);
            if (!fc.classList.contains('is-out') || hex(cs.borderTopColor) !== tok('--warn')) faults.push(`${fid}: D the ${p} projection past the reset is not in the warning role`);
            if (!/runs out/.test(g.getAttribute('aria-label'))) faults.push(`${fid}: D the ${p} gauge's name does not say it runs out`); }
          else if (!/at the reset/.test(g.getAttribute('aria-label'))) faults.push(`${fid}: D the ${p} gauge's name does not give the forecast`); }
        for (const id of ['8.1', '8.2', '8.3']) { const f = need(id, 'D'); if (f && !f.querySelector('[data-fc-warn]')) faults.push(`${id}: D no provider is shown running out before its reset`); }
        out.d = { gaugesWithForecast: gauges, warnings: warns }; }

      // ---- E · where work gets stuck ----------------------------------------------------------------------------------------------------
      { let rows = 0, tasks = 0;
        for (const id of ['7.1', '7.T-1440', '7.T-411', '7.T-750', '7.T-ok-411']) need(id, 'E');
        for (const p of inVp('[data-stuck]')) { const fid = fidOf(p); if (!all('[data-stuck-row]', p).length) faults.push(`${fid}: E the panel lists no task`);
          for (const row of all('[data-stuck-row]', p)) { rows++; const bar = row.querySelector('.sk-bar[role="img"]'), a = row.querySelector('a[href^="#/steps/"]');
            if (!a) faults.push(`${fid}: E the row ${row.dataset.stuckRow} does not link to its task`);
            if (!bar || !/(queued|working|in review|awaiting publication) \d/.test(bar.getAttribute('aria-label') || '')) faults.push(`${fid}: E the row ${row.dataset.stuckRow} has no stage timeline that reads as text`);
            else { const parts = bar.getAttribute('aria-label').split(', '), segs = all('.tl-seg', bar); if (parts.length !== segs.length) faults.push(`${fid}: E the timeline of ${row.dataset.stuckRow} draws ${segs.length} stages and names ${parts.length}`);
              const tot = parts.reduce((s, x) => s + mins(x), 0), bw = R(bar).width; segs.forEach((sg, i) => { const want = mins(parts[i]) / tot * bw; if (Math.abs(R(sg).width - want) > Math.max(1.5, bw * 0.01)) faults.push(`${fid}: E stage ${i + 1} of ${row.dataset.stuckRow} is ${R(sg).width.toFixed(1)} px for ${parts[i]} (${want.toFixed(1)} expected)`); }); }
            const fails = +(row.querySelector('.sk-r')?.textContent.match(/(\d+) reviews? failed/)?.[1] || 0), two = row.querySelector('[data-two-fail]');
            if ((fails >= 2) !== !!two) faults.push(`${fid}: E the two-failed-reviews warning does not follow the count on ${row.dataset.stuckRow}`);
            if (two && !two.querySelector('.sg.g-warn')) faults.push(`${fid}: E the warning on ${row.dataset.stuckRow} has no glyph`); } }
        for (const t of inVp('[data-task]')) { tasks++; const fid = fidOf(t), rounds = all('[data-round]', t), fail = rounds.filter(x => /FAIL/.test(x.textContent)).length, al = t.querySelector('.alert[data-two-fail]');
          if ((fail >= 2) !== !!al) faults.push(`${fid}: E ${fail} failed rounds and ${al ? 'a' : 'no'} two-failed-reviews alert`);
          rounds.forEach((x, i) => { if (+x.dataset.round !== i + 1) faults.push(`${fid}: E review rounds are out of order`); if (!x.querySelector('.sg') || !/\d\d:\d\d/.test(x.textContent)) faults.push(`${fid}: E round ${i + 1} lacks its verdict glyph or time`); });
          const slow = all('[data-slowest]', t), trs = all('tbody tr', slow[0]?.closest('table') || t).filter(tr => tr.querySelector('td.num'));
          if (slow.length !== 1) { faults.push(`${fid}: E ${slow.length} stages are marked slowest`); continue; }
          const tm = tr => mins(tr.querySelector('td.num').textContent), mx = Math.max(...trs.map(tm)); if (tm(slow[0]) !== mx) faults.push(`${fid}: E the stage marked slowest took ${tm(slow[0])} m; the longest took ${mx} m`);
          if (!/slowest/.test(slow[0].textContent)) faults.push(`${fid}: E the slowest stage is marked by colour alone`);
          if (!t.querySelector('.sk-bar[role="img"]')) faults.push(`${fid}: E the task has no stage timeline`); }
        // the Dashboard: median time per stage over 7 days, the slowest one said in words
        let dash = 0; for (const vp of all('#app .vp')) { const ms = all('[data-stage-med]', vp); if (!ms.length) continue; dash++; const fid = fidOf(vp), val = Object.fromEntries(ms.map(m => [m.dataset.stageMed, m.textContent.trim()]));
          for (const k of ['queued', 'working', 'in review', 'delivered']) if (!/\d/.test(val[k] || '')) faults.push(`${fid}: E the Dashboard gives no median for “${k}”`);
          for (const m of ms) { if (!vis(m)) continue; const cell = R(m.closest('.f-stage')); for (const p of m.children) if (R(p).right > cell.right + 0.5) faults.push(`${fid}: E the median “${m.textContent.trim()}” runs ${(R(p).right - cell.right).toFixed(1)} px out of its stage, into the next one`); }
          const slow = ms.filter(m => /slowest/.test(m.textContent)); if (slow.length !== 1) faults.push(`${fid}: E ${slow.length} Dashboard stages say slowest`);
          else if (mins(slow[0].textContent) !== Math.max(...ms.map(m => mins(m.textContent)))) faults.push(`${fid}: E the Dashboard stage that says slowest is not the longest`);
          if (!/median/.test(vp.textContent) || !/7 days/.test(vp.textContent)) faults.push(`${fid}: E the Dashboard does not say “median … 7 days”`); }
        out.e = { stuckRows: rows, taskPages: tasks, dashboardsWithMedians: dash }; }

      // ---- F · links from Telegram -------------------------------------------------------------------------------------------------------
      { const open = {};
        for (const [id, kind] of [['T.card', 'card'], ['T.post', 'post']]) { const f = need(id, 'F'); if (!f) continue; const tg = f.querySelector(`[data-telegram="${kind}"]`), tx = tg?.querySelector('[data-telegram-text]');
          if (!tx) { faults.push(`${id}: F no Telegram ${kind} is drawn`); continue; }
          const ps = all(':scope > p', tx), last = ps[ps.length - 1], a = last?.querySelector('a[data-tg-open]'); if (last && [...tx.children].slice([...tx.children].indexOf(last) + 1).some(e => !e.matches('.tg-time'))) faults.push(`${id}: F something follows the link line besides Telegram's own time`);
          if (!a || last.textContent.trim() !== 'Open on dev ›') faults.push(`${id}: F the ${kind}'s last line is “${last?.textContent.trim()}”, not “Open on dev ›”`);
          else { open[kind] = a.dataset.tgOpen; if (a.getAttribute('href') !== '#' + a.dataset.tgOpen || !/^\/[a-z]+\/.+/.test(a.dataset.tgOpen)) faults.push(`${id}: F the link (${a.dataset.tgOpen}) does not name a page and an item`); } }
        for (const [id, kind] of [['T.card-land-411', 'card'], ['T.card-land-1440', 'card'], ['T.post-land-411', 'post'], ['T.post-land-1440', 'post'], ['T.live', 'card']]) { const f = need(id, 'F'); if (!f) continue;
          const hit = all('[data-arrived]', f); if (hit.length !== 1) { faults.push(`${id}: F ${hit.length} items are highlighted`); continue; }
          const h = hit[0]; if (id !== 'T.card-land-1440' && open[kind] && f.dataset.url !== open[kind]) faults.push(`${id}: F the landing is ${f.dataset.url}; the ${kind} links to ${open[kind]}`);
          if (/^step-/.test(h.id) && !f.dataset.url.endsWith('/' + h.id.replace(/^step-/, ''))) faults.push(`${id}: F the address is ${f.dataset.url} and the lit item is #${h.id}`);
          const hr = R(h), vr = R(f.querySelector('.vp')), sc = h.closest('.t-scroll'), sr = sc ? R(sc) : vr;
          if (hr.top < Math.max(vr.top, sr.top) - 0.5 || hr.bottom > Math.min(vr.bottom, sr.bottom) + 0.5) faults.push(`${id}: F the item is not scrolled into view (${hr.top.toFixed(0)}–${hr.bottom.toFixed(0)} in ${Math.max(vr.top, sr.top).toFixed(0)}–${Math.min(vr.bottom, sr.bottom).toFixed(0)})`);
          const cs = getComputedStyle(h);
          if (id === 'T.live') { if (cs.animationName !== 'landed' || cs.animationDuration !== '2s' || cs.animationIterationCount !== '1') faults.push(`${id}: F the highlight is not one 2 s animation (${cs.animationName} ${cs.animationDuration} × ${cs.animationIterationCount})`); }
          else if (h.dataset.arrived !== 'hold' || hex(cs.backgroundColor) !== tok('--select')) faults.push(`${id}: F the still frame does not hold the highlight`); }
        out.f = { links: open }; }

      // ---- G1 · I7 · clickable list row ----------------------------------------------------------------------------------------------------
      { let n = 0; const K = F('K.1440');
        for (const row of inVp('.lrow')) { if (!vis(row)) continue; n++; const fid = fidOf(row), t = row.querySelector('.lrow-t')?.textContent.trim().slice(0, 28);
          if (!row.matches('a[href], button')) faults.push(`${fid}: G1 the row “${t}” is neither one link nor one button`);
          if (!t) faults.push(`${fid}: G1 a row without a title`);
          if (row.querySelector('a, button, input, select, textarea')) faults.push(`${fid}: G1 the row “${t}” holds another control inside it`);
          const h = R(row).height, lines = 1 + all('.lrow-m', row).filter(vis).length;
          if (isTouch(row) && h < 43.5) faults.push(`${fid}: G1 the row “${t}” is ${h.toFixed(1)} px on touch`);
          if (!isTouch(row) && lines === 1 && h > 34.5) faults.push(`${fid}: G1 a one-line row is ${h.toFixed(1)} px at a desk: not dense`);
          if (row.matches('.two')) { const end = row.querySelector('.lrow-end.col'), es = all('.lrow-e', end || row); if (!end || es.length !== 2) faults.push(`${fid}: I7 the two-line row “${t}” has no end column of two lines`);
            else if (Wof(row) >= 600 && !row.closest('.tline') && Math.abs(R(es[0]).right - R(es[1]).right) > 0.5) faults.push(`${fid}: I7 the end column of “${t}” is not right-aligned`); }
          const wrap = row.closest('.lrow-wrap'); if (wrap) { const act = wrap.querySelector('.lrow-act'); if (!act || !act.getAttribute('aria-label')) faults.push(`${fid}: I7 the row “${t}” has no named trailing action`); else if (Math.abs(R(act).height - R(row).height) > 0.5 || Math.abs(R(act).top - R(row).top) > 0.5) faults.push(`${fid}: I7 the trailing action of “${t}” does not span the row (${R(act).height.toFixed(1)} vs ${R(row).height.toFixed(1)})`);
            if (act && act.contains(row)) faults.push(`${fid}: I7 the trailing action is inside the row's link`); } }
        if (K) for (const [st, sel] of [['hover', '.lrow.is-hover'], ['focus', '.lrow.is-focus'], ['pressed', '.lrow.is-active'], ['current', '.lrow[aria-current]'], ['disabled', '.lrow:disabled, .lrow[aria-disabled="true"]']]) if (!K.querySelector(sel)) faults.push(`K.1440: G1 the kit does not show the ${st} row`);
        out.g1 = { rows: n }; }

      // ---- G2 · image thumbnail and lightbox --------------------------------------------------------------------------------------------------
      { let n = 0; for (const t of inVp('[data-thumb]')) { if (!vis(t)) continue; n++; const fid = fidOf(t), img = t.querySelector('img'), alt = t.dataset.alt || '', r = R(t);
          if (!t.matches('button[aria-haspopup="dialog"]')) faults.push(`${fid}: G2 a thumbnail that is not a button opening a dialog`);
          if (!alt || t.getAttribute('aria-label') !== `Open larger: ${alt}`) faults.push(`${fid}: G2 a thumbnail's name is not “Open larger: <what the picture shows>”`);
          if (!img || img.getAttribute('alt') !== '') faults.push(`${fid}: G2 the small picture repeats its words (alt must be empty; the button carries them)`);
          const ar = t.matches('.r-1x1') ? 1 : 4 / 3; if (Math.abs(r.width / r.height - ar) > 0.02) faults.push(`${fid}: G2 a thumbnail is ${r.width.toFixed(0)} × ${r.height.toFixed(0)}, not ${ar === 1 ? '1 : 1' : '4 : 3'}`);
          if (isTouch(t) && Math.min(r.width, r.height) < 43.5) faults.push(`${fid}: G2 a thumbnail under 44 px on touch`); }
        for (const id of ['K.G2-1440', 'K.G2-411']) { const f = need(id, 'G2'); if (!f) continue; const lb = f.querySelector('[data-lightbox] .dlg.lightbox');
          if (!lb || lb.getAttribute('role') !== 'dialog' || lb.getAttribute('aria-modal') !== 'true' || !lb.getAttribute('aria-label')) { faults.push(`${id}: G2 the lightbox is not a named modal dialog built from the kit dialog`); continue; }
          const big = lb.querySelector('.lightbox-img img'); if (!big || big.getAttribute('alt') !== lb.getAttribute('aria-label')) faults.push(`${id}: G2 the large picture does not carry the alt text`);
          if (!lb.querySelector('button[data-lightbox-close][aria-label]')) faults.push(`${id}: G2 the lightbox has no named close button`);
          const lr = R(lb), vr = R(f.querySelector('.vp')); if (lr.left < vr.left - 0.5 || lr.right > vr.right + 0.5 || lr.top < vr.top - 0.5 || lr.bottom > vr.bottom + 0.5) faults.push(`${id}: G2 the lightbox leaves the screen`); }
        out.g2 = { thumbnails: n }; }

      // ---- G3 · two-handle range ----------------------------------------------------------------------------------------------------------------
      { let n = 0; for (const g of inVp('[data-rng2]')) { if (!vis(g)) continue; n++; const fid = fidOf(g), lo = g.querySelector('input.rng2-lo'), hi = g.querySelector('input.rng2-hi'), o = g.querySelector('output');
          if (!lo || !hi || g.getAttribute('role') !== 'group' || !g.getAttribute('aria-labelledby')) { faults.push(`${fid}: G3 a range that is not a named group of two sliders`); continue; }
          if (!/from$/.test(lo.getAttribute('aria-label')) || !/to$/.test(hi.getAttribute('aria-label'))) faults.push(`${fid}: G3 the handles are not named “… from” and “… to”`);
          if (+lo.value > +hi.value) faults.push(`${fid}: G3 the handles have crossed (${lo.value} > ${hi.value})`);
          if (!o || !o.textContent.includes(lo.value) || !o.textContent.includes(hi.value)) faults.push(`${fid}: G3 the values are not shown (${o?.textContent})`);
          if (!lo.getAttribute('aria-valuetext') || !hi.getAttribute('aria-valuetext')) faults.push(`${fid}: G3 a handle does not read its value with its unit`);
          const tw = parseFloat(getComputedStyle(g).getPropertyValue('--tw')); if (isTouch(g) && tw < 44) faults.push(`${fid}: G3 a ${tw} px handle on touch`); if (isTouch(g) && R(lo).height < 43.5) faults.push(`${fid}: G3 the slider is ${R(lo).height} px high on touch`); }
        out.g3 = { ranges: n }; }

      // ---- G4 · document editor --------------------------------------------------------------------------------------------------------------------
      { let n = 0; for (const d of inVp('[data-doc-ed]')) { if (!vis(d)) continue; n++; const fid = fidOf(d), ta = d.querySelector('textarea.inp.doc-ta'), lab = d.querySelector('label');
          if (!ta || !lab || lab.getAttribute('for') !== ta.id) { faults.push(`${fid}: G4 an editor without a labelled text area in the text-field style`); continue; }
          if (ta.scrollHeight > ta.clientHeight + 1) faults.push(`${fid}: G4 the editor scrolls inside itself instead of growing (${ta.scrollHeight} in ${ta.clientHeight})`);
          const cnt = d.querySelector('[data-doc-cnt]'); if (d.dataset.max && (!cnt || !cnt.textContent.replace(/,/g, '').includes(`${ta.value.length} / ${d.dataset.max}`))) faults.push(`${fid}: G4 a limited editor does not count its characters (${cnt?.textContent})`);
          if (ta.getAttribute('aria-invalid') === 'true' && !d.querySelector('[data-doc-msg] .sg, .fld-msg .sg')) faults.push(`${fid}: G4 the error state has no message with a glyph`); }
        const K = F('K.1440'); if (K) { if (!K.querySelector('.doc-ta[readonly]')) faults.push('K.1440: G4 the kit does not show the read-only editor'); if (!K.querySelector('.doc-ta[aria-invalid="true"]')) faults.push('K.1440: G4 the kit does not show the error state'); if (!K.querySelector('.doc-ta.is-hover') || !K.querySelector('.doc-ta.is-focus')) faults.push('K.1440: G4 the kit does not show the hover and focus states'); }
        out.g4 = { editors: n }; }

      // ---- H1 · the eight role and job marks are shapes ---------------------------------------------------------------------------------------------
      { const CH = '★◎⚒⌕◇✎▤▦', ids = ['rm-star', 'rm-target', 'rm-tools', 'rm-lens', 'rm-diamond', 'rm-pencil', 'rm-lines', 'rm-grid'];
        for (const id of ids) if (!document.querySelector(`symbol#${id}`)) faults.push(`H1 the sprite has no shape #${id}`);
        const w = document.createTreeWalker(document.querySelector('#app'), NodeFilter.SHOW_TEXT); let leaks = 0;
        for (let t = w.nextNode(); t; t = w.nextNode()) { if (!t.parentElement.closest('.vp') || t.parentElement.closest('script, style')) continue; for (const c of t.textContent) if (CH.includes(c)) { if (leaks++ < 6) faults.push(`${fidOf(t.parentElement)}: H1 the character “${c}” is still text (“${t.textContent.trim().slice(0, 30)}”)`); } }
        const seen = new Set(); let n = 0; for (const m of inVp('.rm')) { n++; seen.add(m.dataset.rm); const cs = getComputedStyle(m); if (!CH.includes(m.dataset.rm) || m.textContent || (cs.maskImage || cs.webkitMaskImage || 'none') === 'none') faults.push(`${fidOf(m)}: H1 a mark that is not one of the eight shapes`); if (m.getAttribute('aria-hidden') !== 'true') faults.push(`${fidOf(m)}: H1 a mark is read aloud as a picture`); }
        for (const c of CH) if (!seen.has(c)) faults.push(`H1 the mark ${c} is drawn nowhere`);
        out.h1 = { marks: n, shapes: ids.length, charactersLeftAsText: leaks }; }

      // ---- H3 · an icon in a button keeps the button's size wherever the button sits ---------------------------------------------------------------------
      { const sizes = {}; let n = 0;
        for (const s of inVp(':is(.btn, .brand-btn, .wait-act, .chip, .lrow-act) > svg')) { if (!vis(s)) continue; n++; const z = s.currentCSSZoom || 1, r = R(s), key = `${[...s.classList].sort().join('.') || 'svg'}`, v = `${(r.width / z).toFixed(1)} × ${(r.height / z).toFixed(1)}`; (sizes[key] ||= {})[v] = (sizes[key][v] || 0) + 1;
          if (s.closest('.empty') && r.width / z > 16.5) faults.push(`${fidOf(s)}: H3 an icon in a button inside an empty state is ${v}`); }
        for (const [k, v] of Object.entries(sizes)) if (Object.keys(v).length > 1) faults.push(`H3 the button icon “${k}” is drawn in ${Object.keys(v).length} sizes: ${Object.entries(v).map(([a, b]) => `${a} (${b})`).join(', ')}`);
        for (const a of inVp('[data-empty-act]')) { if (!vis(a)) continue; const cellEl = a.closest('.kit-cell'), ref = cellEl && all('[data-empty-ref]', cellEl)[all('[data-empty-act]', cellEl).indexOf(a)]; if (!ref) { faults.push(`${fidOf(a)}: H3 no reference button beside the empty state`); continue; }
          const x = R(a.querySelector('svg')), y = R(ref.querySelector('svg')); if (Math.abs(x.width - y.width) > 0.1 || Math.abs(x.height - y.height) > 0.1) faults.push(`${fidOf(a)}: H3 the button's icon is ${x.width} px in the empty state and ${y.width} px outside it`);
          if (Math.abs(R(a).height - R(ref).height) > 0.1) faults.push(`${fidOf(a)}: H3 the button itself changes size in the empty state`);
          const own = a.closest('.empty').querySelector(':scope > .ic, :scope > .eg > .ic, :scope > .eg > .sg'); if (!own) faults.push(`${fidOf(a)}: H3 the empty state has no mark of its own`); }
        out.h3 = { buttonIcons: n, sizes }; }

      // ---- I1 · wrapping single choice -----------------------------------------------------------------------------------------------------------------
      { let n = 0, wrapped = 0; for (const g of inVp('[data-choice]')) { if (!vis(g)) continue; n++; const fid = fidOf(g), os = all(':scope > button', g), on = os.filter(o => o.getAttribute('aria-checked') === 'true');
          if (g.getAttribute('role') !== 'radiogroup' || !g.getAttribute('aria-label') || !g.matches('.seg.wrap')) faults.push(`${fid}: I1 a choice that is not a named radiogroup with the look of the segmented control`);
          if (os.some(o => o.getAttribute('role') !== 'radio' || o.hasAttribute('aria-pressed'))) faults.push(`${fid}: I1 an option that is not a radio (pressed chips read as multi-select)`);
          if (on.length > 1) faults.push(`${fid}: I1 ${on.length} options are chosen`);
          const tab = os.filter(o => o.tabIndex === 0); if (!g.matches('.is-disabled') && !os.every(o => o.disabled) && (tab.length !== 1 || (on.length && tab[0] !== on[0]))) faults.push(`${fid}: I1 the group is not one stop for Tab, on the chosen option`);
          const gr = R(g), par = R(g.parentElement); if (gr.right > par.right + 0.5) faults.push(`${fid}: I1 the group is wider than its column (${gr.width.toFixed(0)} in ${par.width.toFixed(0)})`);
          for (const o of os) { const r = R(o); if (r.left < gr.left - 0.5 || r.right > gr.right + 0.5) faults.push(`${fid}: I1 the option “${o.textContent.trim()}” leaves its group`); if (o.scrollWidth > o.clientWidth + 1) faults.push(`${fid}: I1 the option “${o.textContent.trim()}” is cut`); }
          if (new Set(os.map(o => Math.round(R(o).top))).size > 1) wrapped++;
          if (on.length && hex(getComputedStyle(on[0]).backgroundColor) !== tok('--select') && !on[0].disabled) faults.push(`${fid}: I1 the chosen option does not carry the selection fill`); }
        for (const nb of inVp('[data-choice-narrow]')) { const os = all('[data-choice] > button', nb); if (new Set(os.map(o => Math.round(R(o).top))).size < 2) faults.push(`${fidOf(nb)}: I1 four options in a narrow column do not wrap`); }
        const c411 = F('K.411') && all('[data-choice]', F('K.411')).find(g => all(':scope > button', g).length === 4); if (c411 && new Set(all(':scope > button', c411).map(o => Math.round(R(o).top))).size < 2) faults.push('K.411: I1 four options on the cover stay on one line');
        out.i1 = { groups: n, wrapped }; }

      // ---- I2 · stacked bar ---------------------------------------------------------------------------------------------------------------------------------
      { let n = 0, empties = 0; for (const s of inVp('[data-sbar]')) { if (!vis(s)) continue; n++; const fid = fidOf(s), tr = s.querySelector('.sbar-track[role="img"]'), segs = all('.sbar-seg', tr || s), key = all('.sbar-key > li', s), lab = tr?.getAttribute('aria-label') || '', tot = s.querySelector('.sbar-t')?.textContent.trim();
          if (!tr || !segs.length) { faults.push(`${fid}: I2 a stacked bar without a named track`); continue; }
          if (segs.every(x => !+x.dataset.n)) { empties++; if (!/\b0\b/.test(tot || '') || !/nothing/i.test(lab) || key.length !== 1 || segs.length !== 1) faults.push(`${fid}: I2 a bar with nothing in it does not say so once, in words`); continue; }
          if (!tot || !/\d/.test(tot)) faults.push(`${fid}: I2 the bar has no total as text`);
          const sum = segs.reduce((a, x) => a + +x.dataset.n, 0), bw = R(tr).width, gaps = (segs.length - 1) * (parseFloat(getComputedStyle(tr).columnGap) || 0);
          for (const x of segs) { if (!lab.includes(x.dataset.tip)) faults.push(`${fid}: I2 the bar's name does not read the part “${x.dataset.tip}”`); const want = +x.dataset.n / sum * (bw - gaps); if (Math.abs(R(x).width - want) > 1.5) faults.push(`${fid}: I2 the part “${x.dataset.tip}” is ${R(x).width.toFixed(1)} px, ${want.toFixed(1)} expected`);
            const bg = hex(getComputedStyle(x).backgroundColor); if (bg === '#000000' || getComputedStyle(x).backgroundColor === 'rgba(0, 0, 0, 0)') faults.push(`${fid}: I2 a part has no colour`); }
          // a part of nothing has no segment and keeps its legend entry, so the reader sees it is zero, not missing
          if (key.length < segs.length || key.filter(k => !/(^|\D)0(\D|$)/.test(k.textContent)).length !== segs.length) faults.push(`${fid}: I2 the legend (${key.length} entries, ${key.filter(k => /(^|\D)0(\D|$)/.test(k.textContent)).length} of nothing) does not match the ${segs.length} parts drawn`);
          for (const k of key) if (!k.querySelector('.sg, .ch-sw') || !/\d/.test(k.textContent)) faults.push(`${fid}: I2 a legend entry lacks its glyph or its number (“${k.textContent.trim()}”)`);
          const h = R(tr).height; if (h < 7.5 || h > 10.5) faults.push(`${fid}: I2 the bar is ${h} px high`); }
        if (!empties) faults.push('I2 the kit does not show a bar with nothing in it'); out.i2 = { bars: n, emptyBars: empties }; }

      // ---- I3 · timeline --------------------------------------------------------------------------------------------------------------------------------------
      { let n = 0; for (const tl of inVp('.tline')) { if (!vis(tl)) continue; const fid = fidOf(tl), items = all(':scope > .tline-i', tl);
          if (!tl.matches('ol[aria-label]')) faults.push(`${fid}: I3 a timeline that is not a named ordered list`);
          items.forEach((li, i) => { n++; const nd = li.querySelector(':scope > .tline-n'), row = li.querySelector('.lrow'), r = nd && R(nd), rail = getComputedStyle(li, '::before'), last = i === items.length - 1;
            if (!nd || Math.abs(r.width - 24) > 0.5 || Math.abs(r.height - 24) > 0.5) faults.push(`${fid}: I3 node ${i + 1} is ${r ? `${r.width} × ${r.height}` : 'missing'}, not 24 × 24`);
            if (!row) faults.push(`${fid}: I3 item ${i + 1} is not a list row`);
            const drawn = rail.content !== 'none' && rail.display !== 'none' && parseFloat(rail.width) > 0;
            if (last && drawn) faults.push(`${fid}: I3 the rail runs on past the last item`);
            if (!last && (!drawn || Math.abs(parseFloat(rail.width) - 1) > 0.01)) faults.push(`${fid}: I3 no 1 px rail under node ${i + 1}`);
            if (!last && drawn && nd) { const x = R(li).left + parseFloat(rail.left) + 0.5; if (Math.abs(x - (r.left + 12)) > 0.6) faults.push(`${fid}: I3 the rail is ${Math.abs(x - (r.left + 12)).toFixed(1)} px off the node's centre line`); } });
          if (Wof(tl) >= 600) for (const k of [0, 1]) { const xs = items.map(li => all('.lrow-e', li)[k]).filter(Boolean).map(e => R(e).right); if (xs.length > 1 && Math.max(...xs) - Math.min(...xs) > 0.5) faults.push(`${fid}: I3 end column ${k + 1} does not line up down the list (${(Math.max(...xs) - Math.min(...xs)).toFixed(1)} px)`); } }
        out.i3 = { items: n }; }

      // ---- I4 · toolbar ------------------------------------------------------------------------------------------------------------------------------------------
      { let n = 0; for (const tb of inVp('.tbar')) { if (!vis(tb)) continue; n++; const fid = fidOf(tb), gs = all(':scope > .tbar-g', tb), tr = R(tb);
          if (tb.getAttribute('role') !== 'group' || !tb.getAttribute('aria-label')) faults.push(`${fid}: I4 a toolbar that is not a named group`);
          if (tb.children.length !== gs.length) faults.push(`${fid}: I4 a control sits in the toolbar outside a group`);
          for (const g of gs) { const kids = [...g.children].filter(vis), tops = kids.map(k => R(k).top + R(k).height / 2), single = kids.length < 2 || Math.max(...tops) - Math.min(...tops) < 2;
            // a group never breaks in the middle; the one exception is a wrapping choice, which wraps inside itself
            if (!single) faults.push(`${fid}: I4 the group ${g.className.replace('tbar-g ', '')} breaks in the middle`);
            if (R(g).right > tr.right + 0.5 || R(g).left < tr.left - 0.5) faults.push(`${fid}: I4 the group ${g.className.replace('tbar-g ', '')} leaves the toolbar`); }
          const v = tb.querySelector('.tbar-views'), a = tb.querySelector('.tbar-acts'); if (v && a) { if (R(v).left > R(a).left + 0.5 && Math.abs(R(v).top - R(a).top) < 2) faults.push(`${fid}: I4 the views are not on the left`);
            const cs = getComputedStyle(tb), inner = tr.width - parseFloat(cs.paddingLeft) - parseFloat(cs.paddingRight), needW = gs.reduce((x, g) => x + R(g).width, 0) + (gs.length - 1) * (parseFloat(cs.columnGap) || 0), oneLine = Math.abs((R(v).top + R(v).height / 2) - (R(a).top + R(a).height / 2)) <= 1;
            if (Wof(tb) >= 600 && needW <= inner + 0.5 && !oneLine) faults.push(`${fid}: I4 the groups fit one line (${needW.toFixed(0)} of ${inner.toFixed(0)} px) and the toolbar still wraps`);
            if (Wof(tb) < 600 && oneLine && gs.length > 1 && R(v).width < inner - 1 && needW > inner + 0.5) faults.push(`${fid}: I4 under 600 px the groups do not fit and still share a line`);
            if (Math.abs(R(a).right - (tr.right - parseFloat(getComputedStyle(tb).paddingRight))) > 0.6 && Math.abs(R(v).top - R(a).top) < 2) faults.push(`${fid}: I4 the actions are not at the right edge`); } }
        out.i4 = { toolbars: n }; }

      // ---- I5 · a label gives way to its icon: one rule, one breakpoint, and the words that never go --------------------------------------------------------------
      { let n = 0, kept = 0; const { KEEP_WORD: KW, SEND_WORD: SW, SEND_QUIET: SQ } = window.devRenovation.kit;
        for (const b of inVp('.btn.to-ic')) { if (!vis(b)) continue; n++; const fid = fidOf(b), lbl = b.querySelector('.lbl'), name = b.getAttribute('aria-label') || '', w = Wof(b), r = R(b), forced = b.matches('.is-collapsed'), shown = lbl && vis(lbl);
          if (!lbl || !b.querySelector('svg')) { faults.push(`${fid}: I5 a collapsing button without an icon and a label`); continue; }
          if (name !== lbl.textContent.trim() || b.dataset.tip !== name) faults.push(`${fid}: I5 “${lbl.textContent.trim()}” does not keep its name and tooltip when its word goes`);
          if (KW.test(name) || SW.test(name) || b.matches('.pri, .danger')) faults.push(`${fid}: I5 “${name}” must always keep its word`);
          const want = !(w < 600 || forced); if (shown !== want) faults.push(`${fid}: I5 at ${w} px the word of “${name}” is ${shown ? 'shown' : 'hidden'}`);
          if (!shown && Math.abs(r.width - r.height) > 0.5) faults.push(`${fid}: I5 the icon-only “${name}” is ${r.width.toFixed(1)} × ${r.height.toFixed(1)}, not a square`); }
        for (const b of inVp('[data-keep-word]')) { if (!vis(b)) continue; kept++; const t = b.textContent.trim(); if (!(KW.test(t) || SW.test(t)) || !vis(b.querySelector('span')) || b.matches('.to-ic, .ibtn')) faults.push(`${fidOf(b)}: I5 the keep-word action “${t}” lost its word`); }
        for (const w of ['Approve', 'Confirm', 'Stop', 'Pay vendor', 'Refund', 'Delete']) if (!KW.test(w)) faults.push(`I5 the rule lets “${w}” lose its word`);
        for (const w of ['Send', 'Send as j3w1', 'Reply', 'Post']) if (!SW.test(w)) faults.push(`I5 the rule does not treat “${w}” as sending`);
        // sending (C-R3): the word may go only where the page names a receiver that is not a person
        let sends = 0, quiet = 0; for (const b of inVp('button, a.btn')) { if (!vis(b) || b.closest('[data-not-site], .tg, .kbd-mock')) continue; const name = (b.getAttribute('aria-label') || b.textContent || '').trim(); if (!SW.test(name) || b.matches('.brand-btn, [role="radio"], [role="tab"], .lrow, .chip')) continue; sends++;
          const worded = [...b.querySelectorAll('span')].some(x => vis(x) && SW.test(x.textContent)) || [...b.childNodes].some(x => x.nodeType === 3 && SW.test(x.textContent)), to = b.dataset.sendTo || '';
          if (!worded) { quiet++; if (!SQ.includes(to)) faults.push(`${fidOf(b)}: I5 “${name}” is an icon alone and ${to ? `goes to “${to}”` : 'names no receiver'}: a message that speaks for j3w1 or reaches a seller keeps its word`); if (b.dataset.tip !== name) faults.push(`${fidOf(b)}: I5 the icon-only “${name}” has no tooltip`); } }
        if (!inVp('[data-send-demo] [data-send-to="agent"].ibtn').some(vis) || !inVp('[data-send-demo] [data-keep-word]').some(vis)) faults.push('I5 the kit does not show both kinds of send');
        out.i5 = { sendActions: sends, sendIconAlone: quiet };
        for (const w of ['Download', 'Versions', 'Filter', 'Sort', 'Search', 'Refresh', 'Copy', 'Edit', 'Close', 'History']) if (KW.test(w)) faults.push(`I5 the rule keeps the word of “${w}”`);
        if (!kept) faults.push('I5 the kit shows no action that keeps its word');
        if (!inVp('[data-tip-hold-demo] .tip').some(vis)) faults.push('I5 the kit does not draw the name shown on a long press');
        Object.assign(out.i5, { collapsing: n, keepWord: kept }); if (!document.querySelector('symbol#ic-attach')) faults.push('I5 the sprite has no attach icon'); }

      // ---- I6 · reading measure ----------------------------------------------------------------------------------------------------------------------------------------
      { const M = parseFloat(getComputedStyle(root).getPropertyValue('--measure-thread')); if (!(M > 0)) faults.push('I6 the token --measure-thread is not set'); out.i6 = { token: M, widths: {} };
        for (const [id, w] of [['K.I6-1366', 1366], ['K.I6-1920', 1920], ['K.I6-3440', 3440]]) { const f = need(id, 'I6'); if (!f) continue; const m = f.querySelector('[data-measure]'), z = m.currentCSSZoom || 1, r = R(m), pr = R(m.parentElement), ps = getComputedStyle(m.parentElement), inner = (pr.width - (parseFloat(ps.paddingLeft) + parseFloat(ps.paddingRight)) * z) / z, mw = r.width / z; out.i6.widths[id] = +mw.toFixed(1);
          if (+f.querySelector('.vp').dataset.w !== w) faults.push(`${id}: I6 the frame is not ${w} px wide`);
          if (mw > M + 0.5) faults.push(`${id}: I6 the column is ${mw.toFixed(0)} px, wider than the measure (${M})`);
          if (inner <= M && Math.abs(mw - inner) > 0.5) faults.push(`${id}: I6 a column narrower than the measure is changed (${mw.toFixed(0)} of ${inner.toFixed(0)})`);
          if (inner > M && Math.abs(mw - M) > 0.5) faults.push(`${id}: I6 the column is ${mw.toFixed(0)} px, not the measure`);
          const l = r.left - pr.left, rt = pr.right - r.right; if (Math.abs(l - rt) > 1) faults.push(`${id}: I6 the column is not centred (${l.toFixed(0)} left, ${rt.toFixed(0)} right)`); } }

      // ---- I8 · a badge is a short state; no kit part inside a run of text ------------------------------------------------------------------------------------------------
      { let badges = 0, parts = 0, maxW = 0, timed = 0;
        for (const b of inVp('.badge')) { if (!vis(b)) continue; const wrong = b.closest('[data-kit-wrong]'), words = b.textContent.trim().split(/\s+/).filter(Boolean).length, cs = getComputedStyle(b), lines = Math.round(R(b).height / parseFloat(cs.lineHeight));
          if (wrong) continue; badges++; maxW = Math.max(maxW, words);
          // a short China time is part of the state, not a detail: "Sent 19:14", "Due Wed 19:02", "Nov 3"
          const bare = b.textContent.replace(/\b(?:(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) )?\d{1,2}:\d{2}\b/g, ' ').replace(/\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) \d{1,2}\b/g, ' ').trim(), bw = bare.split(/\s+/).filter(Boolean).length; if (bare !== b.textContent.trim()) timed++;
          if (bw > 4) faults.push(`${fidOf(b)}: I8 the badge “${b.textContent.trim()}” holds ${bw} words: a badge is a state of a few words, details sit beside it`);
          if (/[:;]/.test(bare)) faults.push(`${fidOf(b)}: I8 the badge “${b.textContent.trim()}” carries a detail after a colon`);
          if (lines > 1 || b.scrollWidth > b.clientWidth + 1) faults.push(`${fidOf(b)}: I8 the badge “${b.textContent.trim()}” wraps or is cut`); }
        for (const e of inVp(':is(.badge, .chip, .btn, .ibtn, .brand-btn, .seg, .sw, .cbx, .inp, .t-sel, .t-date, .thumb, .lrow, .rng, .rng2, .sbar)')) { if (!vis(e) || e.closest('[data-kit-wrong]')) continue; parts++;
          const run = [...e.parentElement.childNodes].some(x => x.nodeType === 3 && x.textContent.trim()), inl = getComputedStyle(e.parentElement).display === 'inline' && e.parentElement.matches('p, em, strong, b, i, small, a, span') && [...e.parentElement.childNodes].some(x => x !== e && (x.nodeType === 3 ? x.textContent.trim() : vis(x)));
          if (run || (inl && e.parentElement.closest('p, .t-m, .lrow-t, .lrow-m'))) faults.push(`${fidOf(e)}: I8 the ${e.className.split(' ')[0]} “${(e.textContent || e.getAttribute('aria-label') || '').trim().slice(0, 24)}” sits inside a run of text (${e.parentElement.tagName.toLowerCase()}.${e.parentElement.className})`); }
        const wrong = new Set(inVp('[data-kit-wrong]').map(e => e.dataset.kitWrong)); for (const k of ['badge-long', 'in-text-run']) if (!wrong.has(k)) faults.push(`I8 the kit does not show the wrong case “${k}” beside the right one`);
        for (const w of inVp('[data-kit-wrong]')) if (!w.closest('.kit-cell')) faults.push(`${fidOf(w)}: I8 a wrong example outside the kit`);
        if (!timed || !inVp('[data-badge-time] .badge').some(vis)) faults.push('I8 the kit does not show a badge with a short time as a right case');
        for (const [t, ok] of [['Sent 19:14', true], ['Due Wed 19:02', true], ['Nov 3', true], ['Unsupported currency: PEN', false], ['Ratio 3:2', false]]) { const bare = t.replace(/\b(?:(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) )?\d{1,2}:\d{2}\b/g, ' ').replace(/\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) \d{1,2}\b/g, ' '); if (!/[:;]/.test(bare) !== ok) faults.push(`I8 the time rule reads “${t}” wrongly`); }
        out.i8 = { badges, badgesWithTime: timed, longestBadgeWords: maxW, partsChecked: parts, wrongExamples: [...wrong] }; }

      // ---- I9 · message bubble ------------------------------------------------------------------------------------------------------------------------------------------------
      { const RB = parseFloat(getComputedStyle(root).getPropertyValue('--radius-bubble')); if (!(RB > 0)) faults.push('I9 the token --radius-bubble is not set');
        // C-D40 (j3w1): the radius is for a plain message. A box that holds a control is square
        const CTL = 'button, [role="button"], .btn, .lrow, input, select, textarea';
        // the bubble is the only rounded box of the kit; the round dots and the two older round marks are shapes, not boxes
        const round = all('#app .vp *').filter(e => { const c = getComputedStyle(e); return [c.borderTopLeftRadius, c.borderTopRightRadius, c.borderBottomLeftRadius, c.borderBottomRightRadius].some(v => parseFloat(v) > 0); });
        const odd = [...new Set(round.filter(e => !e.matches('.msg, [data-radius-sample], .dot, .nd.hd, .em')).map(e => `${fidOf(e)} ${e.tagName.toLowerCase()}.${e.className}`))]; for (const o of odd.slice(0, 8)) faults.push(`I9 a rounded corner outside the message bubble: ${o}`);
        const roundCtl = round.filter(e => e.matches(CTL) || e.querySelector(CTL)), wrongRound = roundCtl.filter(e => e.closest('[data-kit-wrong="rounded-button"]'));
        for (const e of roundCtl) if (!wrongRound.includes(e)) faults.push(`${fidOf(e)}: I9 a rounded box holds a button: ${e.tagName.toLowerCase()}.${String(e.className).slice(0, 40)} (C-D40: it must be square)`);
        if (!wrongRound.length) faults.push('I9 the kit shows no wrong case of a rounded bubble with a button, or the rule does not find it');
      out.i9 = { radius: RB, wrongExamples: wrongRound.length }; }

      // ---- I10 · money direction ------------------------------------------------------------------------------------------------------------------------------------------------
      { const T = { '--money-in': '--ok', '--money-out': '--danger-text', '--money-out-fill': '--danger-border', '--money-in-tint': '--ok-tint', '--money-out-tint': '--danger-tint' }; for (const [a, b] of Object.entries(T)) if (tok(a) !== tok(b) || !getComputedStyle(root).getPropertyValue(a).trim()) faults.push(`I10 ${a} is ${tok(a)}, not ${b} (${tok(b)})`);
        let n = 0; for (const m of inVp('.money')) { if (!vis(m)) continue; n++; const fid = fidOf(m), d = m.dataset.money, s = m.querySelector('.money-s')?.textContent, num = m.querySelector('.money-n'), col = hex(getComputedStyle(num).color), off = m.closest(':disabled, [aria-disabled="true"]');
          if (d && s !== (d === 'in' ? '+' : '−')) faults.push(`${fid}: I10 money ${d} without its sign (“${m.textContent.trim()}”)`);
          if (!d && (s || /[+−-]/.test(m.textContent))) faults.push(`${fid}: I10 an amount with no direction carries a sign`);
          if (!d && !off && [tok('--money-in'), tok('--money-out'), tok('--money-out-fill')].includes(col)) faults.push(`${fid}: I10 an amount with no direction is drawn in a money colour (${col}): red means money out and nothing else`);
          if (d && !off && col !== tok(d === 'in' ? '--money-in' : '--money-out')) faults.push(`${fid}: I10 money ${d} is ${col}`);
          if (d && !m.querySelector('.vh')?.textContent.includes(`money ${d}`)) faults.push(`${fid}: I10 the direction is not said to a screen reader`);
          if (m.matches('.tint') && d && hex(getComputedStyle(m).backgroundColor) !== tok(d === 'in' ? '--money-in-tint' : '--money-out-tint')) faults.push(`${fid}: I10 the ${d} tint is ${hex(getComputedStyle(m).backgroundColor)}`); }
        let bars = 0; for (const c of inVp('[data-mbars]')) { if (!vis(c)) continue; const fid = fidOf(c), tbl = c.querySelector('[role="table"][aria-label]'); if (!tbl) { faults.push(`${fid}: I10 the chart is not a named table of amounts`); continue; }
          const rows = all('.mb-row:not(.vh-row):not(.total)', c); let scale = null;
          for (const row of rows) { const o = row.querySelector('.mbar.m-out'), i = row.querySelector('.mbar.m-in'), ov = row.querySelector('.mb-v.out .money-n'), iv = row.querySelector('.mb-v.in .money-n'), num = e => +e.textContent.replace(/[^\d.]/g, ''); bars += 2;
            if (hex(getComputedStyle(o).backgroundColor) !== tok('--money-out-fill') || hex(getComputedStyle(i).backgroundColor) !== tok('--money-in')) faults.push(`${fid}: I10 a bar is not in its direction's colour`);
            const ob = R(o.parentElement), ib = R(i.parentElement); if (Math.abs(R(o).right - ob.right) > 0.5 || Math.abs(R(i).left - ib.left) > 0.5 || Math.abs(ob.right - ib.left) > 0.5) faults.push(`${fid}: I10 the bars do not meet at one axis, out to the left and in to the right`);
            for (const [bar, v, box] of [[o, num(ov), ob], [i, num(iv), ib]]) { if (!v) { if (R(bar).width > 0.5) faults.push(`${fid}: I10 a bar is drawn for nothing`); continue; } const sc = R(bar).width / v; if (scale === null) scale = { sc, w: box.width }; else if (Math.abs(sc - scale.sc) * v > 1.5 || Math.abs(box.width - scale.w) > 0.5) faults.push(`${fid}: I10 the two directions are not drawn on one scale`); } }
          const tot = c.querySelector('.mb-row.total'); if (!tot || all('.money', tot).length !== 2) faults.push(`${fid}: I10 the chart has no totals`);
          if (all('.mbars-key .ch-sw', c).length !== 2 || !/− out/.test(c.querySelector('.mbars-key').textContent) || !/\+ in/.test(c.querySelector('.mbars-key').textContent)) faults.push(`${fid}: I10 the key does not give each direction with its sign`); }
        if (!inVp('[data-money-pair]').some(vis) || !inVp('.lrow .money').some(vis)) faults.push('I10 the kit lacks the amount pair or the movement row');
        out.i10 = { amounts: n, bars }; }

      // ---- I11 · the compact kit: drawn sizes at a desk and on touch, and the tap area ---------------------------------------------------------------------------------------------
      { const WANT = { mouse: { '.btn:not(.sm):not(.ibtn):not(.lrow-act):not(.utb-inbox):not(.to-ic)': [26, 9], '.btn.sm:not(.ibtn)': [22, 7], '.ibtn:not(.sm)': [26, null, 26], '.brand-btn': [26, 9], '.seg:not(.sm):not(.wrap) > button': [24, 8], '.t-sel-btn': [24, null], '.chip': [22, 7], '.sw': [26, null], '.t-date-box': [26, null], '.t-date-day': [26, null], '.menu-item': [26, null], '.t-sel-opt': [26, null] },
          touch: { '.btn:not(.sm):not(.ibtn):not(.lrow-act):not(.utb-inbox):not(.to-ic)': [32, 9], '.btn.sm:not(.ibtn)': [28, 7], '.ibtn:not(.sm)': [32, null, 32], '.brand-btn': [32, 9], '.seg:not(.sm):not(.wrap) > button': [32, 8], '.t-sel-btn': [32, null], '.chip': [24, 7], '.sw': [32, null], '.t-date-box': [36, null], '.t-date-day': [44, null], '.menu-item': [44, null], '.t-sel-opt': [44, null] } };
        const seen = { mouse: {}, touch: {} };
        for (const mode of ['mouse', 'touch']) for (const [sel, [h, pad, w]] of Object.entries(WANT[mode])) { let n = 0; for (const e of inVp(sel)) { if (!vis(e) || isTouch(e) !== (mode === 'touch') || e.closest('.am3, .kbd-mock, .ph-dock, .split, [data-not-site], .tg') || e.matches('.split > *, .utb *, .sub-bar *, .lrow-act, .msg *')) continue; n++; const z = e.currentCSSZoom || 1, r = R(e), cs = getComputedStyle(e), hh = r.height / z;
              // v3.2.1: a button beside a field in one row (.code-row) has the field's drawn height, 36 on touch, not a lone button's 32 (rule R1 checks the pair)
              const hw = mode === 'touch' && e.matches('.code-row > :is(.btn, .brand-btn, .wait-act)') ? 36 : h;
              const okH = sel === '.menu-item' || sel === '.t-sel-opt' ? hh >= h - 0.5 && (mode === 'touch' || hh <= h + 18.5) : Math.abs(hh - hw) <= 0.5;
              if (!okH) faults.push(`${fidOf(e)}: I11 ${sel.split(':')[0]} “${(e.textContent || e.getAttribute('aria-label') || '').trim().slice(0, 18)}” is ${hh.toFixed(1)} px high with ${mode === 'touch' ? 'touch' : 'a mouse'}, not ${hw}`);
              if (pad !== null && !e.matches('.ibtn, .to-ic') && Math.abs(parseFloat(cs.paddingLeft) - pad) > 0.5) faults.push(`${fidOf(e)}: I11 ${sel.split(':')[0]} has ${cs.paddingLeft} of inner padding, not ${pad}px`);
              if (w && Math.abs(r.width / z - w) > 0.5) faults.push(`${fidOf(e)}: I11 ${sel.split(':')[0]} is ${(r.width / z).toFixed(1)} px wide, not ${w}`); }
            seen[mode][sel.split(':')[0]] = n; if (!n) faults.push(`I11 no ${sel.split(':')[0]} was measured with ${mode === 'touch' ? 'touch' : 'a mouse'}`); }
        // nothing in the kit is drawn 44 px high on touch any more except rows that stack with no gap
        const TOK = { '--ctl-h': ['26px', '32px'], '--ctl-pad': ['9px', '9px'], '--inp-h': ['26px', '36px'], '--seg-h': ['24px', '32px'], '--chip-h': ['22px', '24px'], '--row-h': ['26px', '44px'], '--day-h': ['26px', '44px'], '--hit': ['44px', '44px'] }, tv = F('K.411')?.querySelector('.vp'), mv = F('K.1440')?.querySelector('.vp');
        for (const [k, [m, t]] of Object.entries(TOK)) { if (mv && getComputedStyle(mv).getPropertyValue(k).trim() !== m) faults.push(`I11 ${k} is ${getComputedStyle(mv).getPropertyValue(k).trim()} at a desk, not ${m}`); if (tv && getComputedStyle(tv).getPropertyValue(k).trim() !== t) faults.push(`I11 ${k} is ${getComputedStyle(tv).getPropertyValue(k).trim()} on touch, not ${t}`); }
        const bd = inVp('.badge').find(vis); if (bd) { const cs = getComputedStyle(bd); if (cs.paddingLeft !== '5px' || cs.lineHeight !== '16px') faults.push(`I11 a badge has ${cs.paddingLeft} padding on a ${cs.lineHeight} line, not 5px on 16px`); }
        out.i11 = { measured: seen }; }

      return { faults, out };
    });
    v32Faults.push(...r.faults); Object.assign(v32, r.out);

    // ---- behaviours, tried for real ------------------------------------------------------------------------------------------
    // A · the count opens and closes its list
    { const f = page.locator('[data-frame="2.1"]'), b = f.locator('.utb-inbox'); await b.scrollIntoViewIfNeeded(); await b.click(); const open = await f.locator('[data-inbox]').count(), ex = await b.getAttribute('aria-expanded'), rows = await f.locator('[data-inbox-row]').count(), n = +(await b.getAttribute('data-inbox-count'));
      await page.keyboard.press('Escape'); const closed = await f.locator('[data-inbox]').count();
      if (open !== 1 || ex !== 'true' || rows !== n || closed !== 0) v32Faults.push(`A the count does not open its list and Esc does not close it (open ${open}, expanded ${ex}, rows ${rows} of ${n}, after Esc ${closed})`); }
    // G2 · a thumbnail opens the lightbox, Esc closes it, focus returns
    { const f = page.locator('[data-frame="K.1440"]'), t = f.locator('[data-thumb]').first(); await t.scrollIntoViewIfNeeded(); await t.click(); const open = await f.locator('[data-lightbox] [role="dialog"]').count(), inDlg = await page.evaluate(() => !!document.activeElement.closest('[data-lightbox]'));
      await page.keyboard.press('Escape'); const closed = await f.locator('[data-lightbox]').count(), back = await t.evaluate(e => e === document.activeElement), ex = await t.getAttribute('aria-expanded');
      if (open !== 1 || !inDlg || closed !== 0 || !back || ex !== 'false') v32Faults.push(`G2 the lightbox does not open, take focus, close on Esc and give focus back (open ${open}, focus inside ${inDlg}, after Esc ${closed}, focus back ${back}, expanded ${ex})`); }
    // G3 · keyboard steps on each handle; the handles never cross
    { const g = page.locator('[data-frame="K.1440"] [data-rng2]:not(.is-disabled)').first(), lo = g.locator('.rng2-lo'), hi = g.locator('.rng2-hi'); await lo.scrollIntoViewIfNeeded(); const v0 = +(await lo.inputValue()), step = +(await lo.getAttribute('step')) || 1;
      await lo.focus(); await page.keyboard.press('ArrowRight'); const v1 = +(await lo.inputValue()); await page.keyboard.press('End'); const loEnd = +(await lo.inputValue()), hiV = +(await hi.inputValue());
      await hi.focus(); await page.keyboard.press('Home'); const hiHome = +(await hi.inputValue()), out = (await g.locator('output').textContent()).trim();
      if (v1 !== v0 + step || loEnd > hiV || hiHome < loEnd || !out.includes(String(loEnd)) || !out.includes(String(hiHome))) v32Faults.push(`G3 the handles do not step and stop at each other (from ${v0} → ${v1} → End ${loEnd}; to ${hiV} → Home ${hiHome}; shown “${out}”)`);
      v32.g3.keyboard = { from: [v0, v1, loEnd], to: [hiV, hiHome], shown: out }; }
    // G4 · the editor grows with its text and counts it
    { const ta = page.locator('[data-frame="K.1440"] [data-doc-ed][data-max] textarea:not([readonly])').first(); await ta.scrollIntoViewIfNeeded(); const h0 = (await ta.boundingBox()).height; await ta.focus(); await page.keyboard.press('Control+End'); await page.keyboard.type('\nA new line.\nAnother line.\nAnd one more.');
      const h1 = (await ta.boundingBox()).height, len = (await ta.inputValue()).length, cnt = (await ta.locator('xpath=ancestor::*[@data-doc-ed]').locator('[data-doc-cnt]').textContent()).replace(/,/g, ''), inner = await ta.evaluate(e => e.scrollHeight - e.clientHeight);
      if (!(h1 > h0 + 30) || inner > 1 || !cnt.startsWith(`${len} /`)) v32Faults.push(`G4 the editor does not grow with its text and count it (${h0} → ${h1} px, inner scroll ${inner}, count “${cnt}” for ${len})`); v32.g4.grows = [h0, h1]; }
    // I1 · a click and the arrow keys move the one choice
    { const g = page.locator('[data-frame="K.1440"] [data-choice]:not(.is-disabled)').first(), os = g.locator('button'); await g.scrollIntoViewIfNeeded(); await os.nth(1).click(); const a = await os.evaluateAll(x => x.map(o => o.getAttribute('aria-checked') + o.tabIndex).join());
      await page.keyboard.press('ArrowRight'); const b = await os.evaluateAll(x => x.map(o => o.getAttribute('aria-checked') + o.tabIndex).join()), foc = await os.nth(2).evaluate(e => e === document.activeElement);
      await page.keyboard.press('Home'); const c = await os.evaluateAll(x => x.findIndex(o => o.getAttribute('aria-checked') === 'true'));
      if (!a.startsWith('false-1,true0') || !b.startsWith('false-1,false-1,true0') || !foc || c !== 0) v32Faults.push(`I1 a click and the arrow keys do not move the one choice (${a} | ${b} | focus ${foc} | Home → ${c})`); }
    // I5 · on touch a press held for half a second shows the name and does not fire the action
    { const b = page.locator('[data-frame="K.411"] .tbar .btn.to-ic').first(); await b.scrollIntoViewIfNeeded(); await b.evaluate(e => { window.__fired = 0; e.addEventListener('click', () => window.__fired++); });
      const ev = (type, o = {}) => b.evaluate((e, [type, o]) => { const r = e.getBoundingClientRect(); e.dispatchEvent(new PointerEvent(type, { bubbles: true, cancelable: true, pointerType: 'touch', clientX: r.left + 5, clientY: r.top + 5, ...o })); }, [type, o]);
      await ev('pointerdown'); await page.waitForTimeout(650); const tip = await page.evaluate(() => { const t = document.getElementById('tip'); return t && !t.hidden ? t.textContent.trim() : ''; });
      await ev('pointerup'); await b.evaluate(e => e.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))); const firedHeld = await page.evaluate(() => window.__fired);
      await page.waitForTimeout(1700); const gone = await page.evaluate(() => document.getElementById('tip').hidden);
      await ev('pointerdown'); await page.waitForTimeout(120); await ev('pointerup'); await b.evaluate(e => e.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))); const firedTap = await page.evaluate(() => window.__fired);
      const name = await b.getAttribute('aria-label');
      if (tip !== name || firedHeld !== 0 || !gone || firedTap !== 1) v32Faults.push(`I5 the long press does not show the name without firing (shown “${tip}” for “${name}”, fired after a hold ${firedHeld}, tooltip gone ${gone}, fired by a tap ${firedTap})`); v32.i5.longPress = { shown: tip, firedAfterHold: firedHeld, firedByTap: firedTap }; }
    // I2 · reduced motion: the bar does not ease
    { await page.emulateMedia({ reducedMotion: 'reduce' }); const d = await page.evaluate(() => [...document.querySelectorAll('#app .vp .sbar-seg, #app .vp [data-arrived]')].map(e => { const c = getComputedStyle(e); return e.matches('.sbar-seg') ? c.transitionDuration : c.animationName === 'none' ? 'step-end' : c.animationTimingFunction; })); await page.emulateMedia({ reducedMotion: 'no-preference' });
      const bad = d.filter(x => !/^0s|^steps|^step-end/.test(x)); if (bad.length) v32Faults.push(`I2 / F with reduced motion ${bad.length} parts still ease (${[...new Set(bad)].join(', ')})`); v32.i2.reducedMotionParts = d.length; }
  }
  assert.deepEqual(v32Faults, [], `v3.2 violations (${v32Faults.length}):\n${v32Faults.slice(0, 160).join('\n')}`);
  summary.v32 = v32;

  // ==========================================================================
  // v3.2.1 · removals (D83), helpers that escape their arguments, a button beside a field
  // ==========================================================================
  { const f321 = [], v321 = {};
    // 1 · what was removed stays removed: the tap-area attribute, the legacy button name, the exports nothing used
    const sharedText = {}; for (const f of ['ui.css', 'helpers.js', 'agent-map.js']) sharedText[f] = await readFile(join(dir, 'shared', `${SVof(f)}-${f}`), 'utf8');
    for (const [what, re] of [['the attribute data-hit-44', /data-hit-44/], ['the class .row-btn', /\brow-btn\b/], ['a block of legacy names', /legacy names kept/i]]) {
      if (re.test(htmlText)) f321.push(`removed code is back in the deck: ${what}`);
      for (const [f, t] of Object.entries(sharedText)) if (re.test(t)) f321.push(`removed code is back in shared/${VERSION_LABEL}-${f}: ${what}`); }
    const exp = t => (t.match(/window\.CE(?:UI|AM) = \{ ([^}]*?)(?:, get AM_CH|\s*\})/) || [, ''])[1].split(', ').filter(Boolean);
    const ceui = exp(sharedText['helpers.js']), ceam = exp(sharedText['agent-map.js']);
    for (const n of ['hit', 'pill']) if (ceui.includes(n)) f321.push(`the helpers export ${n} again`);
    for (const n of ['AM_SG']) if (ceam.includes(n)) f321.push(`the engine exports ${n} again`);
    for (const n of ['raw', 'esc', 'url']) if (!ceui.includes(n)) f321.push(`the helpers do not export ${n}`);
    v321.exports = { helpers: ceui.length, engine: ceam.length + 1 };
    // 2 · the tap area the attribute gave is now the kit's own ::after: on touch every link that had it is still 44 px to the finger
    //     (buttons are measured by the D29 rule above); and no control's tap area is larger than twice 44 px, which is what a
    //     ::after without a positioned parent became in v3.2 ("Task page ›" covered its whole page)
    const tap = await page.evaluate(() => { const bad = []; let links = 0, wide = 0; for (const e of document.querySelectorAll('#app .vp[data-touch] :is(.crumbs a, [data-task-brief] .hd-r a)')) { const r = e.getBoundingClientRect(); if (!r.width) continue; links++; const a = getComputedStyle(e, '::after'), ah = a.content !== 'none' && a.position === 'absolute' ? parseFloat(a.height) : 0; if (Math.max(r.height, ah) < 43.5) bad.push(`${e.closest('[data-frame]').dataset.frame}: touch link “${e.textContent.trim()}” has a ${Math.max(r.height, ah)} px tap area`); }
      for (const e of document.querySelectorAll('#app .vp :is(a, button)')) { const r = e.getBoundingClientRect(); if (!r.width) continue; const a = getComputedStyle(e, '::after'); if (a.content === 'none' || a.position !== 'absolute') continue; const w = parseFloat(a.width), h = parseFloat(a.height); if (h > Math.max(88, r.height * 2) && w > Math.max(88, r.width * 2)) { wide++; bad.push(`${e.closest('[data-frame]').dataset.frame}: the tap area of “${(e.textContent || e.getAttribute('aria-label') || '').trim().slice(0, 30)}” is ${w} × ${h} px`); } }
      return { bad, links, wide }; });
    f321.push(...tap.bad.slice(0, 20)); v321.touchLinks = tap.links;
    // 3 · alignment the sweep lacked
    const r1 = await page.evaluate(() => { const faults = [], out = { rows: 0, lines: 0, controls: 0, fieldButton: 0 };
  // R1 (v3.2.1) · controls that sit side by side in one row share one centre line; a button beside a field has the field's drawn height
  const CTRL = 'button, a.btn, .brand-btn, .wait-act, input:not([type="hidden"]):not([type="range"]):not([type="checkbox"]):not([type="radio"]):not(.t-date-native), select, textarea, .seg, .split, .t-sel-wrap, .t-date-box';
  const FIELD = 'input, select, textarea', BTN = '.btn, .brand-btn, .wait-act';
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0 && getComputedStyle(e).visibility !== 'hidden'; };
  const drawn = e => { const r = e.getBoundingClientRect(), c = getComputedStyle(e); const clear = w => /rgba\(\d+, \d+, \d+, 0\)|transparent/.test(w); const t = clear(c.borderTopColor) ? parseFloat(c.borderTopWidth) : 0, b = clear(c.borderBottomColor) ? parseFloat(c.borderBottomWidth) : 0; return { top: r.top + t, bottom: r.bottom - b, h: r.height - t - b, c: (r.top + t + r.bottom - b) / 2 }; };
  for (const vp of document.querySelectorAll('#app .vp')) { const fid = vp.closest('[data-frame]')?.dataset.frame || '?';
    for (const row of vp.querySelectorAll('*')) { const cs = getComputedStyle(row); if (!/flex/.test(cs.display) || /column/.test(cs.flexDirection)) continue;
      if (row.matches('.kit, .kit-row, .kit-cell, .kit-do, [data-kit-wrong]') || row.closest('[data-kit-wrong], .tmap')) continue;
      const kids = [...row.children].filter(k => k.matches(CTRL) && vis(k) && !['absolute', 'fixed'].includes(getComputedStyle(k).position)); if (kids.length < 2) continue; out.rows++;
      const boxes = kids.map(k => ({ k, d: drawn(k) })), used = new Set();
      for (const a of boxes) { if (used.has(a)) continue; const line = boxes.filter(b => !used.has(b) && Math.min(a.d.bottom, b.d.bottom) - Math.max(a.d.top, b.d.top) > 0.5 * Math.min(a.d.h, b.d.h)); for (const b of line) used.add(b); if (line.length < 2) continue; out.lines++; out.controls += line.length;
        const cs2 = line.map(b => b.d.c), spread = Math.max(...cs2) - Math.min(...cs2);
        if (spread > 0.5) faults.push(`${fid}: R1 controls side by side are ${spread.toFixed(1)} px off one centre line in .${String(row.className).split(' ')[0]}: ${line.map(b => `${b.k.tagName.toLowerCase()}.${String(b.k.className).split(' ').slice(0, 2).join('.')} ${b.d.h}`).join(' | ')}`);
        const f = line.find(b => b.k.matches(FIELD) && !b.k.matches('textarea')); if (f) for (const b of line) if (b.k.matches(BTN) && !b.k.matches('.ibtn, .ghost')) { out.fieldButton++; if (Math.abs(b.d.h - f.d.h) > 0.5) faults.push(`${fid}: R1 a button beside a field is ${b.d.h} px, the field is drawn ${f.d.h} px (${String(b.k.className).split(' ')[0]} in .${String(row.className).split(' ')[0]})`); } } } }
      return { faults, out }; });
    f321.push(...r1.faults.slice(0, 40)); v321.r1 = r1.out;
    if (r1.out.fieldButton < 3) f321.push(`R1 found only ${r1.out.fieldButton} buttons beside a field: the rule lost its subject`);
    // 4 · escaping: one real call of every helper, repeated with a hostile value in each argument; the Agent Map with hostile text
    const escR = await escapeCheck(browser, SVof('helpers.js')); // v3.2.4: the helpers and the engine did not change; their last version is checked
    f321.push(...escR.leaks.slice(0, 40), ...escR.errors.map(e => 'escape check: page error ' + e), ...escR.skipped.map(s => 'escape check could not run: ' + s));
    if (escR.markup < 40 || escR.calls < 2000 || !escR.map || escR.map.draws < 5) f321.push(`escape check ran thin: ${escR.markup} helpers with markup, ${escR.calls} calls, ${escR.map ? escR.map.draws : 0} map draws`);
    v321.escape = { helpers: escR.helpers, writeMarkup: escR.markup, hostileCalls: escR.calls, threw: escR.threw, leaks: escR.leaks.length, mapFields: escR.map && escR.map.fields, mapDraws: escR.map && escR.map.draws };
    assert.deepEqual(f321, [], `v3.2.1 violations (${f321.length}):\n${f321.slice(0, 120).join('\n')}`);
    summary.v321 = v321; }

  // ==========================================================================
  // v3.2.3 (DESIGNER-SPEC-3.2.3) · 1: no HTML-string sink in the shared code; 6: the page functions exported byte for byte;
  // 2: every page drawn by those functions alone, from the deck's fixtures, is the deck's own markup
  // ==========================================================================
  { const f323 = [], v323 = {}, sh = join(dir, 'shared'), SV = VERSION_LABEL, sha = t => createHash('sha256').update(t).digest('hex');
    const SINKS = ['innerHTML', 'outerHTML', 'insertAdjacentHTML', 'createContextualFragment', 'DOMParser', 'document.write'];
    v323.sinkWords = {};
    for (const f of ['helpers.js', 'agent-map.js']) { const t = readFileSync(join(sh, `${SVof(f)}-${f}`), 'utf8'); v323.sinkWords[f] = SINKS.filter(w => t.includes(w)).length; for (const w of SINKS) if (t.includes(w)) f323.push(`1 · shared/${SV}-${f} holds "${w}"`); }
    { const t = readFileSync(join(sh, `${SVof('helpers.js')}-helpers.js`), 'utf8'); if (!/window\.CEUI = \{[^}]*\buseSink\b/.test(t)) f323.push('1 · the helpers do not export useSink'); }
    // item 10: the deck passes the site's own sink, CESite.nodes, byte for byte (one argument, a <template>); the helpers wrap an SVG context themselves
    { const deck = readFileSync(targetPath, 'utf8'); v323.siteSink = deck.split(SITE_NODES).length - 1; if (v323.siteSink !== 1 || !deck.includes('useSink(DECK_SITE.nodes);')) f323.push('10 · the deck does not pass CESite.nodes, byte for byte, as its sink');
      const t = readFileSync(join(sh, `${SVof('helpers.js')}-helpers.js`), 'utf8'); if (!t.includes('SINK(`<svg xmlns="${SVG_NS}">${String(markup)}</svg>`)') || /SINK\(ctx/.test(t)) f323.push('10 · the helpers do not call the sink with the markup alone, wrapping an SVG context'); }
    const pf = join(sh, `${SVof('pages.js')}-pages.js`), MARK = '// ---- e-pages, byte for byte ----\n';
    if (!existsSync(pf)) f323.push(`6 · shared/${SVof('pages.js')}-pages.js is missing`);
    else {
      const t = readFileSync(pf, 'utf8'), i = t.indexOf(MARK), head = i < 0 ? '' : t.slice(0, i), body = i < 0 ? '' : t.slice(i + MARK.length);
      v323.pages = { bytes: Buffer.byteLength(t), sha256: sha(t), partBytes: Buffer.byteLength(body) };
      if (i < 0 || !head.includes('REFERENCE MARKUP. The site never loads this file.') || head.split('\n').some(l => l && !l.startsWith('// '))) f323.push(`6 · shared/${SVof('pages.js')}-pages.js does not open with the reference-markup header`);
      const at = htmlText.indexOf(body);
      if (!body || at < 0 || htmlText.indexOf(body, at + 1) >= 0) f323.push(`6 · shared/${SVof('pages.js')}-pages.js is not the deck's e-pages part, byte for byte`);
      else { if (htmlText[at - 1] !== '\n' || !htmlText.slice(at + body.length).startsWith('\n  /* ==========================================================================\n     AGENT MAP · DATA')) f323.push('6 · the deck\'s e-pages part does not begin and end where pages.js does'); v323.pages.inDeckAt = at; }
      const SAMPLE = /\b(SHIP14|USE7|RAM24|TIMELINE_ITEMS|STEP_750|WAITING_MIX|WAITING_25|SLEEPING_WORK|DASH_RELEASES|RECENT_ANSWERS|INBOX|SINCE|STUCK|STAGE_MED|QH_PAUSED|QH_QUEUED|PREV_ITEMS|CHROME|BOARD|STEPS|RELEASES|USAGE|PHONE|BROWSER|PASSWORDS|FILES|SYSTEM|MACHINE|AM_DATA\w*|AM_SETS|AM_LOG|AM_ISSUE_NAMES|AM_STREAM)\b/g;
      const DECK = /\b(devRenovation|matrixHtml|mountMaps|amPlayStart|AM_PLAY|galleryFrame|frame\(|vpOf)\b/g;
      const code = body.replace(/\/\*[\s\S]*?\*\//g, '').replace(/(^|\s)\/\/.*$/gm, '$1');   // the names in code, not in the comments that title its sections
      const named = [...new Set([...code.matchAll(SAMPLE)].map(m => m[1]))], deckNames = [...new Set([...code.matchAll(DECK)].map(m => m[1]))];
      if (named.length) f323.push(`6 · pages.js names deck sample data: ${named.join(', ')}`);
      if (deckNames.length) f323.push(`6 · pages.js names deck code: ${deckNames.join(', ')}`);
      // 2 · the shared helpers, the engine and pages.js on an empty page, FX = the deck's fixtures (as JSON, what a site adapter gets):
      //     every page at every screen size gives the deck's markup (the uid in a map's settings aside)
      const fx = await page.evaluate(() => JSON.parse(JSON.stringify(window.devRenovation.fixtures())));
      const helpersJs = readFileSync(join(sh, `${SVof('helpers.js')}-helpers.js`), 'utf8'), engineJs = readFileSync(join(sh, `${SVof('agent-map.js')}-agent-map.js`), 'utf8');
      const ceui = (helpersJs.match(/window\.CEUI = \{ ([^}]*) \}/) || [, ''])[1], ceam = (engineJs.match(/window\.CEAM = \{ ([^}]*?), get AM_CH/) || [, ''])[1];
      const sp = await browser.newPage(); const se = []; sp.on('pageerror', e => se.push(e.message));
      await sp.setContent('<!DOCTYPE html><html><head><meta charset="utf-8"></head><body></body></html>');
      await sp.addScriptTag({ content: helpersJs }); await sp.addScriptTag({ content: `window.CEUI.useSink(${SITE_SINK});` }); await sp.addScriptTag({ content: engineJs });
      await sp.addScriptTag({ content: `(() => { const { ${ceui} } = window.CEUI; const { ${ceam} } = window.CEAM; let FX = ${JSON.stringify(fx)}; /* the site sets the top bar's two values from its snapshot; here, the way the deck does */ { const all = n => [n, ...(n.kids || []).flatMap(all)], d = FX.agents[17]; DEFAULTS.working = [...d.analysts, ...d.scouts, ...d.leads].flatMap(all).filter(n => n.st === 'working').length; DEFAULTS.inbox = FX.needsYou; }\n${body}\nwindow.__P = { pgWork, pgAgents, pgReleases, pgSteps, pgStepDetail, pgTask, pgUsage, pgSystem, pgMachine, pgPreviews, pgPhone, pgBrowser, pgFiles, pgPasswords }; })();` });
      const CALLS = { work: ['pgWork', { waiting: 2 }], agents: ['pgAgents', { set: 17 }], agent: ['pgAgents', { set: 17, sel: 'wk-750b' }], releases: ['pgReleases', {}], steps: ['pgSteps', {}], step: ['pgStepDetail', {}], task: ['pgTask', {}], usage: ['pgUsage', {}], system: ['pgSystem', {}], machine: ['pgMachine', { level: 'calm' }], previews: ['pgPreviews', { count: 4 }], phone: ['pgPhone', {}], browser: ['pgBrowser', {}], files: ['pgFiles', {}], passwords: ['pgPasswords', {}] };
      const keys = await page.evaluate(() => window.devRenovation.pageKeys());
      if (JSON.stringify(keys) !== JSON.stringify(Object.keys(CALLS))) f323.push(`2 · the deck's pages are ${keys.join(', ')}; this rule knows ${Object.keys(CALLS).join(', ')}`);
      const norm = h => h.replace(/&quot;uid&quot;:\d+|"uid":\d+/g, 'uid'); let same = 0, drawn = 0;
      for (const [k, [fn, o]] of Object.entries(CALLS)) for (const w of [3440, 2560, 1920, 1440, 1024, 768, 750, 411, 390]) {
        drawn++; const H = { 3440: 1440, 2560: 1440, 1920: 1080, 1440: 900, 1024: 768, 768: 1024, 750: 665, 411: 793, 390: 844 }[w];
        const a = norm(await page.evaluate(([k, w]) => window.devRenovation.pageFrom(k, w, null, 1), [k, w]));
        const b = norm(await sp.evaluate(([fn, o, W, H]) => { try { return window.CEUI.rmR(window.CEUI.raw(window.__P[fn]({ W, H, uid: 1, touch: window.CEUI.isTouch(W) }, o))); } catch (e) { return 'THREW ' + e.message; } }, [fn, o, w, H]));
        if (a === b) same++; else { let i = 0; while (a[i] === b[i]) i++; f323.push(`2 · ${k} at ${w}: pages.js from fixtures differs from the deck at ${i}: …${a.slice(i - 40, i + 50)}… | …${b.slice(i - 40, i + 50)}…`); } }
      v323.pagesFromFixtures = `${same} of ${drawn} page draws equal to the deck`;
      if (se.length) f323.push(`2 · pages.js does not run on its own: ${se.slice(0, 2).join(' | ')}`);
      await sp.close(); }
    // 11 · #797: an unknown seat says "state not reported" ("state not recognised" for a status word the map does not know), carries the
    //      hollow ? mark, and never the idle mark or the word idle: on the node, in its tooltip, in its drawer; and the sample fleet has one
    { const u = await page.evaluate(() => { const out = { nodes: 0, frames: new Set(), drawers: 0, faults: [] }, SAY = /state not (reported|recognised)/;
        for (const n of document.querySelectorAll('#app .am3-n.s-unknown')) { const fid = n.closest('[data-frame]')?.dataset.frame || '?', tip = n.dataset.tip || '', row = n.querySelector('.r2, .r1'); out.nodes++; out.frames.add(fid);
          if (!n.querySelector('.sg.g-unknown')) out.faults.push(`${fid}/${n.dataset.id}: 11 the unknown node has no ? mark`);
          if (n.querySelector('.sg.g-neutral')) out.faults.push(`${fid}/${n.dataset.id}: 11 the unknown node carries the idle mark`);
          if (/\bidle\b/.test(n.textContent + ' ' + tip)) out.faults.push(`${fid}/${n.dataset.id}: 11 the unknown node says idle`);
          if (!SAY.test(tip) || !/last read/.test(tip)) out.faults.push(`${fid}/${n.dataset.id}: 11 the tooltip does not say the state is not reported and when it was last read`);
          if (!n.classList.contains('t-chip') && !SAY.test(n.querySelector('.stw')?.textContent || '')) out.faults.push(`${fid}/${n.dataset.id}: 11 the node's state word is not "state not reported"`); }
        for (const d of document.querySelectorAll('#app [data-am-drawer]')) { const chip = d.querySelector('.drw-hd .sub .st'); if (!chip || !chip.querySelector('.g-unknown')) continue; out.drawers++;
          const fid = d.closest('[data-frame]')?.dataset.frame || '?', sub = d.querySelector('.drw-hd .sub').textContent;
          if (!SAY.test(sub) || !/last read/.test(sub) || /\bidle\b/.test(sub) || chip.querySelector('.g-neutral')) out.faults.push(`${fid}: 11 the drawer of an unknown seat does not say "state not reported … last read" with the ? mark only`); }
        for (const vp of document.querySelectorAll('[data-frame^="V."][data-frame$=".agents"] .vp')) if (!vp.querySelector('.am3-n.s-unknown[data-id="an-08"], .am3-n.is-more')) out.faults.push(`${vp.closest('[data-frame]').dataset.frame}: 11 the sample fleet does not show its unknown Lab seat`);
        if (!document.querySelector('#app .am-legend .sg.g-unknown')) out.faults.push('11 the legend does not list the unknown state');
        return { ...out, frames: [...out.frames].length }; });
      // the words: a node with a status word the map does not know reads "state not recognised"; the engine's own word table, run on its data
      const wp = await browser.newPage(); await wp.setContent('<!DOCTYPE html><html><head><meta charset="utf-8"></head><body></body></html>');
      await wp.addScriptTag({ content: readFileSync(join(sh, `${SVof('helpers.js')}-helpers.js`), 'utf8') }); await wp.addScriptTag({ content: `window.CEUI.useSink(${SITE_SINK});` }); await wp.addScriptTag({ content: readFileSync(join(sh, `${SVof('agent-map.js')}-agent-map.js`), 'utf8') });
      const words = await wp.evaluate(() => { const A = window.CEAM; return A && A.amWord ? [A.amWord({ st: 'unknown' }), A.amWord({ st: 'unknown', words: 'state not recognised' }), A.amTimeWord({ st: 'unknown' }), A.amWord({ st: 'idle' })] : null; }); await wp.close();
      if (!words || words[0] !== 'state not reported' || words[1] !== 'state not recognised' || words[2] !== 'last read' || words[3] !== 'idle') u.faults.push(`11 the engine's words are ${JSON.stringify(words)}`);
      f323.push(...u.faults); v323.unknown = { nodes: u.nodes, frames: u.frames, drawers: u.drawers, words }; }
    // 5 · C7 on Releases: the picker sits closed beside "All projects" in every releases frame; open, its calendar is on top of what it covers
    { const c7 = await page.evaluate(async () => { const out = { closedBeside: 0, frames: [], faults: [] };
        for (const vp of document.querySelectorAll('[data-frame^="V."][data-frame$=".releases"] .vp, [data-frame="6.1"] .vp')) { const fid = vp.closest('[data-frame]').dataset.frame, hd = [...vp.querySelectorAll('.panel-hd')].find(h => h.textContent.includes('What shipped'));
          const sel = hd?.querySelector('.hd-r [data-t-select]'), dp = hd?.querySelector('.hd-r .t-date');
          if (!sel || !dp || sel.nextElementSibling !== dp) out.faults.push(`${fid}: C7 the date picker is not beside "All projects" in the header`);
          else if (!dp.querySelector('.t-date-cal').hidden || dp.querySelector('.t-date-input').value !== 'All' || !dp.querySelector('.t-date-label.vh')) out.faults.push(`${fid}: C7 the default picker is not closed on All with its label named but out of sight`); else out.closedBeside++; }
        for (const id of ['6.3-1440', '6.3-411']) { const f = document.querySelector(`[data-frame="${id}"]`); if (!f) { out.faults.push(`C7 frame ${id} is missing`); continue; }
          const cal = f.querySelector('.t-date-cal:not([hidden])'); if (!cal) { out.faults.push(`${id}: C7 no open calendar`); continue; }
          cal.scrollIntoView({ block: 'center' }); await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
          let hit = 0, days = 0; for (const d of cal.querySelectorAll('.t-date-day')) { days++; const r = d.getBoundingClientRect(), e = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2); if (e && d.contains(e)) hit++; }
          if (!days || hit !== days) out.faults.push(`${id}: C7 ${days - hit} of ${days} calendar days are under something else`); out.frames.push(`${id}: ${hit}/${days} days on top`); }
        for (const [id, want] of [['6.4-1440', 'Dec 3'], ['6.4-411', 'Dec 3'], ['6.5-1440', 'Dec 40'], ['6.5-411', 'Dec 40']]) { const f = document.querySelector(`[data-frame="${id}"] .vp .panel-hd .t-date`); if (!f || f.querySelector('.t-date-input').value !== want) out.faults.push(`${id}: C7 the picker does not show ${want}`); }
        if (!document.querySelector('[data-frame="6.5-411"] .t-date.is-invalid .t-date-msg')) out.faults.push('6.5-411: C7 the invalid state has no message');
        return out; });
      f323.push(...c7.faults); v323.c7 = { closedBesideAllProjects: c7.closedBeside, popover: c7.frames }; }
    assert.deepEqual(f323, [], `v3.2.3 violations (${f323.length}):\n${f323.slice(0, 80).join('\n')}`);
    summary.v323 = v323; }

  // v3.2.4 (DESIGNER-SPEC-3.2.4 §5): System, Machine and Previews draw only what OS already reads (PES-Y, PES-V); the Work
  // waiting card draws #784's parts inline (#789 R2, R3). Each page at all nine screens (the page from the deck's own data) and every
  // deck state frame of the four pages.
  { const f324 = [], v324 = {};
    const W9 = [3440, 2560, 1920, 1440, 1024, 768, 750, 411, 390];
    const drawn = await page.evaluate(W9 => Object.fromEntries(['system', 'machine', 'previews', 'work'].map(k => [k, W9.map(w => [w, String(window.devRenovation.pageFrom(k, w, null, 1))])])), W9);
    const res = await page.evaluate(drawn => {
      const out = { faults: [], counts: { pages: 0, findings: 0, judged: 0, ownerCmds: 0, expired: 0, ownerSteps: 0 } }, F = out.faults, P = new DOMParser();
      const HINT_KEYS = ['relay/custody', 'relay/identity', 'relay/token', 'dev/release', 'admin/store'];
      // the deck's frames of the four pages, plus each page as drawn at each screen
      const roots = [];
      for (const [k, list] of Object.entries(drawn)) for (const [w, html] of list) roots.push([`${k}@${w}`, k, P.parseFromString(html, 'text/html').body]);
      for (const [sec, k] of [['sec-system', 'system'], ['sec-machine', 'machine'], ['sec-previews', 'previews']]) for (const f of document.querySelectorAll(`#${sec} [data-frame]`)) roots.push([f.dataset.frame, k, f]);
      for (const [id, k, r] of roots) {
        out.counts.pages++;
        // the page's own text: a deck frame's caption ("Calm, phone cover") is not part of the page
        const page = r.querySelector('.page') || r, t = page.textContent.replace(/\s+/g, ' ');
        const body = (page.querySelector('.dash') || page).textContent.replace(/\s+/g, ' ');
        if (k === 'system' || k === 'machine') {
          // S1 · no link time, chip, graph or meter, no "live", no sweep count, forecast or ms number
          if (r.querySelector('.lat-chip, .lat-chip-btn, .lat-sheet, section.lat, [data-lat], .lat-mini')) F.push(`${id}: S1 a latency chip, graph, meter or sheet is drawn`);
          for (const [re, what] of [[/\b\d+ ?ms\b/, 'an ms number'], [/full in about/, '"full in about"'], [/\bsweeps\b/, '"sweeps"'], [/live ·/, '"live ·"'], [/\blive\b/i, 'the word live'], [/forecast/i, 'a forecast'], [/TLS 64|64 days|64 d\b/, 'a certificate countdown'], [/hub · healthy|\bhealthy\b/, 'a "healthy" verdict'], [/2 clients/, 'Orca clients'], [/staged none/, '"staged none"'], [/worth a look/, '"worth a look"'], [/handled by agents|has the update planned|is watched/, 'a who-line']])
            if (re.test(t)) F.push(`${id}: S1 ${what} on ${k}`);
          // S2 · the read time and one Refresh button
          if (!/read \d\d:\d\d/.test(t) || [...r.querySelectorAll('button')].filter(b => /^Refresh$/.test(b.textContent.trim())).length !== 1) F.push(`${id}: S2 no "read HH:MM" and one Refresh button`);
          // S3 · every Needs a look card is a stored finding with its judged time; an owner command only for an OWNER_HINTS key
          for (const c of r.querySelectorAll('[data-finding]')) { out.counts.findings++;
            if (/^judged \d\d:\d\d$/.test(c.querySelector('[data-judged]')?.textContent.trim() || '')) out.counts.judged++; else F.push(`${id}: S3 ${c.dataset.finding} carries no judged time`);
            const cmd = c.querySelector('.part-cmd-box'); if (cmd) { out.counts.ownerCmds++; if (!HINT_KEYS.includes(c.dataset.finding)) F.push(`${id}: S3 ${c.dataset.finding} shows a command ce-monitor has no owner hint for`); }
            else if (HINT_KEYS.includes(c.dataset.finding)) F.push(`${id}: S3 ${c.dataset.finding} has an owner hint but no command`); }
          const nl = r.querySelector('[data-needs-look]'); if (nl && nl.dataset.needsLook === 'not-collected' && (r.querySelector('[data-finding]') || /Nothing needs a look/.test(t))) F.push(`${id}: S3 findings not collected but the page guesses`);
        }
        if (k === 'machine') {
          // M1 · plain readings only: no verdict, rule line, threshold mark, 24 h chart, memory by service or tool, space scan
          // (the top bar's .live-dot is the kit's fresh mark every page draws from the shared helpers, not the removed "live · 5 s" reading)
          const gone = [...r.querySelectorAll('.psi-th, .p-rule, [data-fluid-chart="ram24h"], #ram24h, .mem-row, [data-mem-box], .tmap, [data-tmap-box], .live-dot')].filter(n => !n.closest('.utb-status'));
          if (gone.length) F.push(`${id}: M1 a removed Machine part is drawn: ${gone[0].className || gone[0].id}`);
          for (const [re, what] of [[/under pressure|elevated|struggling|\bcalm\b/i, 'a pressure verdict'], [/Where the space goes|Biggest files|partial scan|scanned/, 'the space scan'], [/Show 6 more|Memory by/, 'memory by service or tool'], [/every 2 min|24 h/, 'a trend or schedule']])
            if (re.test(t)) F.push(`${id}: M1 ${what}`);
          if (r.querySelectorAll('.psi-card').length !== 3) F.push(`${id}: M1 ${r.querySelectorAll('.psi-card').length} pressure readings, 3 expected`);
        }
        if (k === 'previews') {
          // P1 · no health word or glyph, no state dots, no story, no certificate countdown
          for (const [re, what] of [[/\b(healthy|failing|starting|Answered OK|Returning \d{3}|Waiting for the first answer)\b/, 'a health word'], [/What it is|Builder|crash log/, 'the story'], [/TLS|64 days|64d/, 'a certificate countdown'], [/\blocal\b.*\bedge\b/, 'the local and edge dots'], [/· public$|running · public/, 'a status verdict']])
            if (re.test(body)) F.push(`${id}: P1 ${what} on Previews`);
          if (r.querySelector('.prev-card .st')) F.push(`${id}: P1 a card carries a status pill`);
          // P2 · an expired record has no Open and is not counted running; every Open goes to the record's address
          for (const c of r.querySelectorAll('.prev-card')) { if (c.classList.contains('is-expired')) { out.counts.expired++; if (c.querySelector('a.card-open-btn')) F.push(`${id}: P2 an expired preview has an Open button`); if (!/expired, awaiting cleanup/.test(c.textContent)) F.push(`${id}: P2 an expired preview does not say "expired, awaiting cleanup"`); }
            else { const a = c.querySelector('a.card-open-btn'); if (!a || !/^https:\/\//.test(a.getAttribute('href') || '')) F.push(`${id}: P2 Open does not go to the preview's address`); } }
          const running = r.querySelectorAll('.prev-card:not(.is-expired)').length, stw = page.querySelector('.utb')?.textContent || t;
          if (r.querySelector('.prev-card') && !new RegExp(`Previews · ${running} running`).test(stw)) F.push(`${id}: P2 the top bar does not count ${running} running`);
        }
        if (k === 'work') {
          // W1 · the owner step draws its parts inline by kind, the typed word to type, no "Open step"; the panel is capped and scrolls
          for (const c of r.querySelectorAll('[data-owner-step]')) { out.counts.ownerSteps++;
            const n = q => c.querySelectorAll(q).length;
            if (n('[data-part="instruction"]') < 1 || n('[data-part="command"]') < 1 || n('[data-part="prompt"]') < 1) F.push(`${id}: W1 the owner step does not draw its parts by kind`);
            if ([...c.querySelectorAll('[data-part="command"]')].some(x => !/where:/.test(x.textContent) || !/Copy command/.test(x.textContent))) F.push(`${id}: W1 a command has no where or "Copy command"`);
            if ([...c.querySelectorAll('[data-part="prompt"]')].some(x => !/Copy prompt · for /.test(x.textContent))) F.push(`${id}: W1 a prompt has no "Copy prompt · for <to>"`);
            const tw = c.querySelector('[data-typed-word] kbd'); if (!tw || tw.textContent !== 'DRAINED' || c.querySelector('input[value], textarea')) F.push(`${id}: W1 DRAINED is not a word to type`);
            if (/Open step/.test(c.textContent)) F.push(`${id}: W1 the owner step still has "Open step"`);
            const box = c.closest('.wait-scroll.t-scroll'); if (!box || !/max-height:\s*\d+px/.test(box.getAttribute('style') || '') || box.getAttribute('role') !== 'region') F.push(`${id}: W1 the waiting cards are not in a capped region that scrolls`); }
          if (!r.querySelector('[data-owner-step]')) F.push(`${id}: W1 no owner step drawn`);
          // W2 · the 14-day total and best day are the sum and the highest day of dashboard.shipped14 (train plus shipped), as drawn
          { const days = window.devRenovation.fixtures().dashboard.shipped14.map(d => d[2] + d[3]), tot = days.reduce((x, y) => x + y, 0), best = Math.max(...days);
            if (!t.includes(`${tot} in 14 days`)) F.push(`${id}: W2 the Shipped today tile does not read "${tot} in 14 days"`);
            const sp = r.querySelector('[aria-label="Shipped per day"] .hd-r'); if (sp && sp.textContent.trim() !== `${tot} total · best day ${best}`) F.push(`${id}: W2 the Shipped per day header reads "${sp.textContent.trim()}"`); }
        }
      }
      // the deck's states say what the spec names
      const T = id => document.querySelector(`[data-frame="${id}"]`)?.textContent.replace(/\s+/g, ' ') || '';
      for (const [id, re] of [['14.A-1440-ok', /Nothing needs a look/], ['14.A-1440-deg', /Needs a look 3/], ['14.A-1440-nc', /Needs a look · not collected/], ['14.A-1440-laptop-2', /offline · seen 14:04/], ['14.A-1440-nck', /not checked/], ['14.L-1440', /laptop-2.*offline · seen 14:04.*read 16:18/], ['14.L-411', /laptop-2.*Seen.*14:04.*Read.*16:18/], ['14.E-1440', /valid for at least 14 more days.*judged 16:12/],
        ['14.M-stress-1440', /os ?judged 16:14 ?disk space on \/home · 93\.0% used \(42\.70 GiB free\)/], ['14.M-part-1440', /\/home is part of \//], ['14.M-nohome-1440', /\/home: not collected/], ['14.M-nomem-1440', /Memory pressure ?not checked/], ['15.X-1440', /expired, awaiting cleanup/], ['15.N-1440', /Previews · not collected/], ['15.0-1440', /No previews running/]])
        if (!re.test(T(id))) F.push(`${id}: the state does not show ${re}`);
      if (document.querySelector('[data-frame="14.L-411"] [data-node="laptop-2"]:not(.sheet)')) F.push('14.L-411: below 600 px the node detail is not a sheet');
      if (document.querySelector('[data-frame="14.E-1440"] [data-node="edge"]')?.textContent.match(/\d+ days? left/)) F.push('14.E-1440: the certificate shows a countdown');
      // W3 · in a capped waiting region, a card that starts in view shows its button in view before any scroll (laid-out deck frames)
      for (const f of document.querySelectorAll('[data-frame$=".work"], [data-frame^="1.N-"], [data-frame^="2.S-"]')) for (const reg of f.querySelectorAll('.wait-scroll.t-scroll')) {
        out.counts.regions = (out.counts.regions || 0) + 1; const top0 = reg.scrollTop; reg.scrollTop = 0; const R = reg.getBoundingClientRect();
        if (R.height) for (const c of reg.querySelectorAll('.wait-card')) { const cr = c.getBoundingClientRect(), b = c.querySelector(':scope > .brand-btn, :scope > .wait-act');
          if (b && cr.top < R.bottom - 1 && b.getBoundingClientRect().bottom > R.bottom + 0.5) F.push(`${f.dataset.frame}: W3 "${b.textContent.trim()}" sits below the waiting panel's cap`); }
        reg.scrollTop = top0; }
      return out; }, drawn);
    f324.push(...res.faults); v324.counts = res.counts;
    if (!res.counts.judged || res.counts.judged !== res.counts.findings) f324.push(`S3 ${res.counts.judged} of ${res.counts.findings} findings carry a judged time`);
    assert.deepEqual(f324, [], `v3.2.4 violations (${f324.length}):\n${f324.slice(0, 80).join('\n')}`);
    summary.v324 = v324; }

  assert.deepEqual(errors, [], `Page errors: ${errors.join('; ')}`);

  if (capture) {
    await mkdir(outDir, { recursive: true });
    await page.setViewportSize({ width: 1540, height: 1400 });
    await page.locator('[data-scale="act"]').click();
    await page.evaluate(() => { const n = document.querySelector('.doc-nav'); if (n) n.style.display = 'none'; });
    await page.waitForTimeout(120);

    const makePlate = async (id, title, items, cols, outName) => {
      await page.evaluate(({ id, title, items, cols }) => {
        const pans = [];
        const plate = document.createElement('div');
        plate.id = id;
        plate.style.cssText = 'position:absolute;top:0;left:0;z-index:99999;background:#000;padding:16px;width:max-content;display:flex;flex-direction:column;gap:14px;';
        const h = document.createElement('div');
        h.style.cssText = 'font:700 15px var(--mono);color:#f4eeee;border-bottom:2px solid #9e231f;padding-bottom:6px;';
        h.textContent = title;
        plate.append(h);
        const grid = document.createElement('div');
        grid.style.cssText = cols > 1
          ? `display:grid;grid-template-columns:repeat(${cols}, max-content);gap:14px;align-items:start;`
          : 'display:flex;flex-direction:column;gap:14px;';
        for (const [fid, capTxt] of items) {
          const box = document.createElement('div');
          box.style.cssText = 'border:1px solid #9e231f;background:#0d0707;';
          const frameEl = document.querySelector(`[data-frame="${fid}"]`);
          const urlStr = frameEl?.dataset.url || '';
          const cap = document.createElement('div');
          cap.style.cssText = 'padding:5px 8px;font:700 11px var(--mono);color:#f4eeee;background:#140b0b;border-bottom:1px solid #482b2b;display:flex;justify-content:space-between;gap:10px;align-items:center;';
          const capL = document.createElement('span');
          capL.textContent = capTxt;
          cap.append(capL);
          if (urlStr) {
            const capU = document.createElement('span');
            capU.style.cssText = 'color:#ffa2a7;border:1px solid #482b2b;background:#000;padding:1px 6px;font-weight:700;';
            capU.textContent = urlStr;
            cap.append(capU);
          }
          const src = frameEl?.querySelector('.vp') || frameEl;
          const c = src.cloneNode(true);
          c.style.transform = ''; c.style.border = '0';
          box.append(cap, c);
          grid.append(box);
          // v3.0: a cloned scroll window keeps the scroll position of its source (the map panned to the open agent)
          const sp = src.querySelectorAll('.is-pan'), cp = c.querySelectorAll('.is-pan');
          sp.forEach((el, i) => pans.push([cp[i], el.scrollTop]));
        }
        plate.append(grid);
        document.body.append(plate);
        for (const [el, top] of pans) el.scrollTop = top;
      }, { id, title, items, cols });
      const out = join(outDir, outName);
      await page.locator(`#${id}`).screenshot({ path: out });
      await page.locator(`#${id}`).evaluate(n => n.remove());
      summary.captures.push(out);
    };

    // 1. d47-d48-parts-urls.png (D47 3 part kinds + DRAINED at 1440 & 411 · D48 URLs + showing 16:18 updating · j3w1/theme b2b76be6 scrollbar)
    await makePlate('exp-4748', 'ITEM 38 (D47 · D48 · j3w1/theme b2b76be6 SCROLLBAR) · TYPED PARTS · SHAREABLE URLS · SHOWING 16:18 UPDATING', [
      ['7.4-1440', '7.4-1440 · D47 Step Detail (instruction · command + where + Copy + manual DRAINED · prompt + ★ Director + Copy)'],
      ['7.4-411', '7.4-411 · D47 Step Detail at phone Cover 411 (all 3 kinds + DRAINED)'],
      ['1.live-states', '1.live-states · D48 Live SSE · showing 16:18 · updating (keeps old data visible) · Reconnecting 15s fallback'],
      ['2.6', '2.6 · j3w1/theme b2b76be6 Scrollbar (#000 track · #c81a1a thumb · #e53935 hover) on 25 Waiting'],
    ], 1, 'd47-d48-parts-urls.png');

    // 2. previews-d43.png (D43 read-first story cards + drawer + Open button + ◐ starting, zero helper/CLI Copy boxes)
    await makePlate('exp-p43', 'ITEM 34 (D43) + D48 URLS · READ, DO NOT OPERATE · PREVIEWS STORY CARDS + OPEN BUTTON + STORY DRAWER', [
      ['15.0-1440', '15.0-1440 · Empty ("No previews running. Ask an agent to start one.")'],
      ['15.1-1440', '15.1-1440 · 1 running, detail open (own URL /previews/ce-preview-smoke)'],
      ['15.4-1440', '15.4-1440 · 4 running (D45 aligned Open → baselines)'],
      ['15.4-411', '15.4-411 · phone Cover 411'],
    ], 1, 'previews-d43.png');

    // 3. complete-deck-411.png (All pages at 411 with D1–D48 applied + D48 URLs)
    await makePlate('exp-all411', 'v3.0 COMPLETE DECK AT phone COVER (411 px) · ALL PAGES WITH D1–D49', [
      ['2.3', 'Workboard (Idea B · ◐ working · D34)'],
      ['6.1', 'Releases (D36 solid #ffa2a7 · all 14 values)'],
      ['7.1', 'Steps list (D34 + D45 quiet details fold)'],
      ['7.4-411', 'Step detail (D47 3 part kinds + DRAINED)'],
      ['8.1', 'Usage (D31 brand bars + D35)'],
      ['9.1-live', 'Agent Map v3 (agent open, signal in flight)'],
      ['10.1', 'Phone (D49: the chip owns the state)'],
      ['11.1', 'Browser (D49: the chip owns the state)'],
      ['12.1b', 'Files (Evidence read-only · single shell)'],
      ['13.1', 'Passwords (GitHub + Default · single shell)'],
      ['14.A-411-deg', 'System Topology A (D43 + D44)'],
      ['14.M-stress-411', 'Machine Care (plain readings; ce-monitor’s disk finding)'],
      ['15.4-411', 'Previews (registry records and time left)'],
    ], 3, 'complete-deck-411.png');

    // ---- v3.0 captures ----------------------------------------------------------------
    const VNAME = { 3440: 'Ultrawide 3440 × 1440', 2560: 'QHD 2560 × 1440', 1920: 'Full HD 1920 × 1080', 1440: 'Laptop 1440 × 900', 1024: 'Tablet landscape 1024 × 768', 768: 'Tablet portrait 768 × 1024', 390: 'Phone 390 × 844', 411: 'phone cover 411 × 793', 750: 'phone inner ~750 × 665 (estimate)' };
    const PAGE_KEYS = ['work', 'agents', 'agent', 'releases', 'steps', 'step', 'task', 'usage', 'system', 'machine', 'previews', 'phone', 'browser', 'files', 'passwords'];
    // 4. the whole deck at 411, 750, 1440 and 3440: all fifteen pages laid out at that viewport
    for (const [vw, cols, chunk] of [[411, 6, 16], [750, 4, 16], [1440, 2, 8], [3440, 1, 6]]) {
      await page.locator(`[data-vp-mode="${vw}"]`).click();
      await page.waitForTimeout(160);
      for (let i = 0, part = 1; i < PAGE_KEYS.length; i += chunk, part++) {
        const keys = PAGE_KEYS.slice(i, i + chunk), many = PAGE_KEYS.length > chunk;
        await makePlate(`deck-${vw}-${part}`, `${VERSION_LABEL} · EVERY PAGE AT ${VNAME[vw].toUpperCase()}${many ? ` · PART ${part}` : ''} · SAMPLE DATA · CHINA TIME`, keys.map(k => [`V.${vw}.${k}`, `${k} · ${VNAME[vw]}`]), cols, `deck-${vw}${many ? `-${part}` : ''}.png`);
      }
    }
    await page.locator('[data-vp-mode="1440"]').click();
    await page.waitForTimeout(160);
    // 5. Agent Map: the chosen map (D59) and, as a before note, the earlier tree with the same 17 agents
    await makePlate('am-vs-1440', 'AGENT MAP · CHOSEN (D59, top) AND THE EARLIER v11.2 TREE, KEPT AS A BEFORE NOTE (below) · SAME 17 AGENTS · 1440 × 900', [['9.C-1440-new', 'the chosen map · crown layout'], ['9.C-1440-v11', 'before: the v11.2 tree (platform names now marks)']], 1, 'agent-map-new-vs-v11-1440.png');
    await makePlate('am-vs-411', 'AGENT MAP · CHOSEN (D59, left) AND THE EARLIER v11.2 TREE, KEPT AS A BEFORE NOTE (right) · SAME 17 AGENTS · phone COVER 411', [['9.C-411-new', 'the chosen map · stack layout'], ['9.C-411-v11', 'before: the v11.2 tree (platform names now marks)']], 2, 'agent-map-new-vs-v11-411.png');
    // 6. Agent Map alone at every viewport with 6, 17 (agent open) and 40 agents
    for (const [vw] of VIEWPORTS_V3) {
      await makePlate(`am-${vw}`, `AGENT MAP · ${VNAME[vw].toUpperCase()} · 6, 17 (AGENT OPEN, SIGNAL IN FLIGHT) AND 40 AGENTS`, [6, 17, 40].map(k => [`9.G.${vw}.${k}`, `${k} agents · ${v3.agentMapLayouts[`9.G.${vw}.${k}`]} (layout / detail level)`]), vw >= 1024 ? 1 : 3, `agent-map-${vw}.png`);
    }
    await makePlate('am-focus', 'AGENT MAP · FOCUS AND CONTEXT · SIGNALS IN FLIGHT (dispatch ↓, PASS ↑, status ↑)', [['9.2-live', '1440 · agent open · three events in flight'], ['9.1-live', 'phone cover · agent open · the map pans above the sheet']], 2, 'agent-map-focus-signal.png');
    // 7. fold and unfold
    await makePlate('fold-work', 'FOLD → UNFOLD · DASHBOARD · COVER 411 × 793 → INNER ~750 × 665 (ESTIMATE)', [['F.work.cover', '1 · closed'], ['F.work.inner', '2 · open']], 2, 'fold-unfold-dashboard.png');
    await makePlate('fold-am', 'FOLD → UNFOLD · AGENT MAP · COVER 411 × 793 → INNER ~750 × 665 (ESTIMATE)', [['F.agents.cover', '1 · closed'], ['F.agents.inner', '2 · open · same agent stays open']], 2, 'fold-unfold-agent-map.png');
    // 8. D49 before and after, component kit, colour roles
    await makePlate('d49', 'D49 · ONE STATE, SHOWN ONCE · /browser TOP BAR BEFORE AND AFTER', [['1.D49-before-1440', 'before · "Connecting" twice'], ['1.D49-after-1440', 'after · one chip'], ['1.D49-before-411', 'before · phone cover'], ['1.D49-after-411', 'after · phone cover']], 1, 'd49-browser-before-after.png');
    await makePlate('kit', 'COMPONENT KIT AND COLOUR ROLES · j3w1/theme 4.0.0', [['K.1440', 'every control is a theme component'], ['5.roles', 'text and status roles with contrast']], 1, 'components-and-colour.png');

    // ---- v3.1 captures ----------------------------------------------------------------
    const shotEl = async (sel, name, pad = 12, maxH = 0) => { const el = page.locator(sel).first(); await el.scrollIntoViewIfNeeded(); await page.waitForTimeout(80); const bb = await el.boundingBox(); const out = join(outDir, name); await page.screenshot({ path: out, clip: { x: Math.max(0, bb.x - pad), y: Math.max(0, bb.y - pad), width: bb.width + pad * 2, height: (maxH ? Math.min(maxH, bb.height) : bb.height) + pad * 2 } }); summary.captures.push(out); };
    await makePlate('p1024', 'A1 · TOUCH SIZE FOLLOWS THE DEVICE · THE SAME 1024 px WINDOW WITH A MOUSE (dense) AND WITH TOUCH (44 px)', [['P.1024-mouse', '1024 × 768 · mouse · pointer: fine'], ['P.1024-touch', '1024 × 768 · touch · pointer: coarse']], 1, 'pointer-1024.png');
    await makePlate('steps411', 'A4 · THE SAMPLE STEP IS AN ORCA UPDATE · DRAINED BELONGS TO sudo omctl host update apply --orca', [['7.4-411', 'phone cover'], ['7.1', 'Steps list, phone cover']], 2, 'steps-411.png');
    await makePlate('tg', 'C1 · D52 · ANSWER IN TELEGRAM · WHITE #ffffff ON #26A5E4, BOLD (2.8 : 1, j3w1\'s choice)', [['2.1', 'Dashboard 1440'], ['5.roles', 'roles table: the recorded exception']], 1, 'telegram-button.png');
    await makePlate('verpop', 'C6 · D54 · THE VERSION POPOVER OPENS FROM ITS ▾ · RIGHT EDGES ALIGNED, 4 px BELOW, INSIDE THE SCREEN', [['2.V-opts', 'phone cover 411']], 1, 'version-popover-411.png');
    await makePlate('fit', 'C13 · D58 · THE MAP FITS ONE SCREEN · 60 AND 80 AGENTS · WIDTH FIRST, THEN LESS DETAIL, THEN FOLDS', [['9.G.1440.60', '60 agents · 1440 × 900'], ['9.G.1440.80', '80 agents · 1440 × 900']], 1, 'agent-map-fit-1440.png');
    await makePlate('fit2', 'C13 · D58 · 60 AND 80 AGENTS ON TABLET AND phone COVER · EVERY ZONE AND EVERYONE WHO NEEDS j3w1 ON THE FIRST SCREEN', [['9.G.1024.80', '80 · 1024 × 768'], ['9.G.768.80', '80 · 768 × 1024'], ['9.G.411.60', '60 · phone cover'], ['9.G.411.80', '80 · phone cover']], 2, 'agent-map-fit-tablet-fold.png');
    await makePlate('lat', 'C16 · C17 · D61 · D62 · LATENCY METER · phone ↔ dev · LIVE, STALE, WARNING, OFFLINE', [['10.L-1440', 'desktop'], ['10.L-750', 'phone inner'], ['10.L-411', 'phone cover: the 44 px row and the sheet\'s meter']], 1, 'latency-states.png');
    await makePlate('latp', 'C17 · THE METER ON THE PHONE PAGE · SIDE PANEL (750, 1440) · ROW UNDER THE KEYS AND ITS SHEET (411)', [['10.4', 'phone inner'], ['10.1', 'phone cover'], ['10.1-sheet', 'phone cover, sheet open']], 3, 'latency-phone.png');
    // v3.2.4: System draws no link time (PES-Y R1); the plates show its reads and ce-monitor's findings instead
    await makePlate('lats', 'v3.2.4 · SYSTEM FROM WHAT CE DEV ALREADY READS · NEEDS A LOOK FROM CE-MONITOR', [['14.A-1440-deg', '1440 · three findings, each with its sweep'], ['14.L-1440', '1440 · laptop-2 selected: state, seen, read']], 1, 'latency-system-1440.png');
    await makePlate('lats4', 'v3.2.4 · phone COVER · A TAP OPENS THE NODE AS A SHEET', [['14.A-411-deg', 'laptop-2 offline · seen 14:04'], ['14.L-411', 'laptop-2 tapped']], 2, 'latency-system-411.png');
    await makePlate('rev', 'C19 · D69 · "IN REVIEW" IS TRUE WHITE #f9faf9 WITH THE i GLYPH · WORKING STAYS BLUE WITH ◐ · FILLS USE THE WHITE AT REDUCED STRENGTH', [['5.roles', 'the Review role beside Info'], ['2.1', 'Dashboard: the flow and the "today" timeline'], ['9.G.1440.40', 'Agent Map: reviewers and counts']], 1, 'review-white.png');
    await shotEl('[data-frame="K.1440"] .kit-cell:has([data-t-date])', 'date-picker.png');
    await shotEl('[data-frame="K.411"] .kit-cell:has([data-t-date])', 'date-picker-411.png');
    await shotEl('[data-frame="K.1440"] .kit-cell:has([data-t-select])', 'combobox.png', 12, 230);
    await shotEl('[data-frame="6.2"] .vp', 'combobox-releases.png', 0);
    await shotEl('[data-frame="3.1440-full"] .vp', 'chart-shipped-train.png', 0);
    await shotEl('[data-frame="K.1440"] .kit-cell:has(.ic-set)', 'icons.png', 12, 300);
    // ---- v3.1.1 captures --------------------------------------------------------------
    await makePlate('order', 'C28 · D76 · MAP, THEN THE SESSION LOG, THEN THE LEGEND · EVERY SCREEN · NO SIDE RAIL', [['9.C-1440-new', '1440 × 900'], ['9.C-411-new', 'phone cover']], 2, 'agent-map-order.png');
    await makePlate('wide6', 'C28 · A SMALL FLEET ON A WIDE SCREEN FILLS THE WIDTH WITH LARGER TYPE AND WIDER CARDS', [['9.G.3440.6', '6 agents · 3440 × 1440 · 16 px type'], ['9.G.1920.6', '6 agents · 1920 × 1080']], 1, 'agent-map-wide-small-fleet.png');
    await makePlate('qh', 'C30 · #667 (Queue and holds panel) · THE DETAIL BEHIND "PAUSED" AND "QUEUED" · NO COUNT OF ITS OWN', [['2.Q-1440', '1440'], ['2.Q-empty', 'nothing held']], 1, 'queue-holds-1440.png');
    await makePlate('qh2', 'C30 · #667 (Queue and holds panel) · phone INNER AND COVER', [['2.Q-750', 'phone inner · five columns'], ['2.Q-411', 'phone cover · a row is three lines']], 2, 'queue-holds-fold.png');
    await makePlate('health', 'C30 · #669 (Seat health badges) · TAB ABSENT AND CLI OLDER · IN THE DETAIL ROW, NEVER THE TITLE ROW', [['9.H-1440', '1440 · the pod lead selected'], ['9.H-411', 'phone cover'], ['9.H-411-sheet', 'phone cover · agent detail']], 2, 'seat-health.png');
    await shotEl('[data-frame="K.1440"] .vp', 'kit-1440.png', 0);
    await shotEl('[data-frame="K.411"] .vp', 'kit-411.png', 0);
    await shotEl('[data-frame="K.1440"] .kit-cell:has(.badge)', 'status-glyphs.png', 12, 300);
    await shotEl('[data-frame="2.1"] [data-sleep-card]', 'sleeping-not-merged.png', 12);
    // ---- v3.2 captures ----------------------------------------------------------------
    await makePlate('v32-inbox', 'A · NEEDS YOU · A COUNT IN THE TOP BAR OPENS THE LIST · CARDS FIRST, THEN PLAN SO FAR POSTS NOT OPENED', [['1.N-1440', '1440 · 2 cards, 3 posts'], ['1.N-750', 'phone inner']], 1, 'needs-you-1440-750.png');
    await makePlate('v32-inbox2', 'A · NEEDS YOU · phone COVER, NOTHING OPEN, POSTS ONLY, A LONG LIST', [['1.N-411', 'phone cover'], ['1.N-zero', 'nothing open'], ['1.N-posts', 'posts only: no warning glyph'], ['1.N-many', '28 items: the list scrolls in its own box']], 2, 'needs-you-states.png');
    await makePlate('v32-routes', 'B · ROUTE ON EVERY AGENT · FALLBACK (INFO BLUE, ↳) AND SILENT (AMBER, ⧖) MARKS · 1440', [['9.R-1440', '1440 · the fallback agent open: asked for, runs on, why']], 1, 'routes-1440.png');
    await makePlate('v32-routes2', 'B · ROUTES, FALLBACK AND SILENCE · phone INNER AND COVER', [['9.R-750', 'phone inner'], ['9.R-411', 'phone cover'], ['9.R-411-sheet', 'phone cover · the silent agent open']], 3, 'routes-fold.png');
    await makePlate('v32-since', 'C · SINCE YOU LAST LOOKED · A STRIP ON THE DASHBOARD, EACH ITEM A LINK · ONE LINE ON THE COVER · GONE WHEN NOTHING CHANGED', [['2.1', '1440'], ['2.S-none', '1440 · nothing changed: no strip']], 1, 'since-1440.png');
    await makePlate('v32-since2', 'C · SINCE YOU LAST LOOKED · phone COVER', [['2.3', 'one line'], ['2.S-none-411', 'nothing changed: no strip']], 2, 'since-411.png');
    await makePlate('v32-fc', 'D · QUOTA RUN-OUT FORECAST · THE DASHED PROJECTION ON EACH GAUGE · AMBER WHEN IT RUNS OUT BEFORE THE RESET', [['8.2', '1440'], ['8.3', 'phone inner']], 1, 'usage-forecast-1440-750.png');
    await makePlate('v32-fc2', 'D · QUOTA RUN-OUT FORECAST · phone COVER', [['8.1', 'phone cover']], 1, 'usage-forecast-411.png');
    await makePlate('v32-stuck', 'E · WHERE WORK GETS STUCK · STEPS: REVIEW ROUNDS AND A STAGE TIMELINE PER TASK', [['7.3', '1440'], ['7.2', 'phone inner']], 1, 'stuck-steps-1440-750.png');
    await makePlate('v32-stuck2', 'E · WHERE WORK GETS STUCK · THE TASK PAGE: ROUNDS, TIME PER STAGE, THE SLOWEST MARKED', [['7.T-1440', '1440 · two reviews failed'], ['7.T-750', 'phone inner']], 1, 'task-1440-750.png');
    await makePlate('v32-stuck3', 'E · WHERE WORK GETS STUCK · phone COVER · STEPS, A TASK AT THE LIMIT, A TASK THAT PASSED', [['7.1', 'Steps'], ['7.T-411', 'two reviews failed'], ['7.T-ok-411', 'passed at the first review']], 3, 'stuck-411.png');
    await makePlate('v32-tg1', 'F · LINKS FROM TELEGRAM · THE CARD AND THE POST END WITH “Open on dev ›” · THE LANDING: SCROLLED INTO VIEW AND LIT FOR 2 s', [['T.card', 'a card in Telegram'], ['T.card-land-411', 'its landing'], ['T.post', 'a Plan so far post'], ['T.post-land-411', 'its landing']], 4, 'telegram-links-411.png');
    await makePlate('v32-tg2', 'F · THE LANDING AT 1440 · A LONG LIST SCROLLS TO ITS ITEM · A POST OPENS ITS FILE', [['T.card-land-1440', 'item 14 of 25'], ['T.post-land-1440', 'the post’s file']], 1, 'telegram-landing-1440.png');
    await makePlate('v32-g2', 'G2 · IMAGE THUMBNAIL OPENS A LIGHTBOX BUILT FROM THE KIT DIALOG', [['K.G2-1440', '1440 × 900'], ['K.G2-411', 'phone cover']], 2, 'lightbox.png');
    await makePlate('v32-i6', 'I6 · READING MEASURE · --measure-thread 1120 px · 1366 UNCHANGED, CENTRED FROM THERE UP', [['K.I6-1366', '1366: the column keeps its width'], ['K.I6-1920', '1920'], ['K.I6-3440', '3440']], 1, 'reading-measure.png');
    for (const [vw] of VIEWPORTS_V3) await shotEl(`[data-frame="K.32.${vw}"] .vp`, `kit-v3.2-${vw}.png`, 0);
    for (const [t, name] of [['Role and job marks', 'role-marks'], ['List row', 'list-row'], ['Image thumbnail · lightbox', 'thumbnail'], ['Wrapping single choice', 'wrapping-choice'], ['Compact sizes · new tokens', 'compact-tokens'], ['Two-handle range', 'range-two-handles'], ['Document editor', 'document-editor'], ['Message bubble', 'message-bubble'], ['Message bubble · every state', 'message-bubble-states'], ['Money in and out', 'money-direction'], ['Two-line row · end column · action', 'two-line-row'], ['Timeline', 'timeline'], ['Stacked bar', 'stacked-bar'], ['Toolbar · label to icon', 'toolbar-label-to-icon'], ['Reading measure', 'reading-measure-cell'], ['Rule: a badge is short', 'rule-badge-short'], ['Rule: no part inside a text run', 'rule-no-part-in-text'], ['Rule: a bubble with a button is square', 'rule-bubble-button-square'], ['Empty state with an action', 'empty-state-action']])
      for (const f of ['K.1440', 'K.411']) { const sel = `[data-frame="${f}"] .kit-cell[data-cell="${t}"]`; if (await page.locator(sel).count()) await shotEl(sel, `kit-${name}${f === 'K.411' ? '-411' : ''}.png`); else throw new Error(`capture: the kit cell “${t}” is missing in ${f}`); }
    // the scrollbar thumb at rest and under the pointer (D55). Headless Chromium hides scrollbars by default, so this one picture
    // comes from a browser started with them shown; the same list is photographed twice.
    { const b3 = await chromium.launch({ executablePath: process.env.CHROMIUM || '/usr/bin/chromium', ignoreDefaultArgs: ['--hide-scrollbars'] });
      try {
        const sp = await b3.newPage({ viewport: { width: 1540, height: 1000 }, colorScheme: 'dark' });
        await sp.goto(pathToFileURL(targetPath).href + '?still'); await sp.evaluate(() => document.fonts.ready); await sp.waitForTimeout(300); await sp.locator('[data-scale="act"]').click();
        const list = sp.locator('[data-frame="2.SR-1440"] .capped-scroll').first(); await list.evaluate(el => el.scrollIntoView({ block: 'center' })); await sp.waitForTimeout(150);
        const bb = await list.boundingBox(), sb = await list.evaluate(el => ({ w: el.offsetWidth - el.clientWidth, ch: el.clientHeight, sh: el.scrollHeight }));
        const clip = { x: bb.x + bb.width - 300, y: bb.y, width: 312, height: Math.min(bb.height, 240) };
        const rest = (await sp.screenshot({ clip })).toString('base64');
        await sp.mouse.move(bb.x + bb.width - Math.max(2, sb.w / 2), bb.y + Math.max(8, bb.height * (sb.ch / sb.sh) / 2)); await sp.waitForTimeout(250);
        const hover = (await sp.screenshot({ clip })).toString('base64');
        await sp.mouse.down(); await sp.waitForTimeout(150); const press = (await sp.screenshot({ clip })).toString('base64'); await sp.mouse.up();
        const pick = b64 => sp.evaluate(async ({ b64, x }) => { const i = new Image(); await new Promise(r => { i.onload = r; i.src = 'data:image/png;base64,' + b64; }); const c = new OffscreenCanvas(i.width, i.height), g = c.getContext('2d'); g.drawImage(i, 0, 0); const d = g.getImageData(Math.round(x), 20, 1, 1).data; return '#' + [d[0], d[1], d[2]].map(v => v.toString(16).padStart(2, '0')).join(''); }, { b64, x: 300 - sb.w / 2 });
        summary.v31.scrollbarCapture = { barWidthPx: sb.w, thumbAtRest: await pick(rest), thumbUnderPointer: await pick(hover), thumbPressed: await pick(press) };
        await sp.setContent(`<body style="margin:0;background:#000;color:#d4868b;font:12px monospace"><div id="s" style="display:grid;grid-template-columns:repeat(3,max-content);gap:12px;padding:14px;width:max-content"><div style="grid-column:1/-1;color:#f4eeee;font-weight:700;letter-spacing:.08em">C8 · D55 · SCROLLBAR THUMB · #c81a1a AT REST · #9e231f UNDER THE POINTER AND PRESSED</div>${[['at rest', rest], ['pointer on the thumb', hover], ['pressed', press]].map(([t, b]) => `<figure style="margin:0"><figcaption style="padding:0 0 4px">${t}</figcaption><img src="data:image/png;base64,${b}" style="display:block"></figure>`).join('')}</div></body>`);
        await sp.waitForTimeout(150);
        const out = join(outDir, 'scrollbar-hover.png'); await sp.locator('#s').screenshot({ path: out }); summary.captures.push(out);
      } finally { await b3.close(); } }
    // the map animating (D57): six moments of the live 1440 frame, 700 ms apart, as one strip
    { const lv = await browser.newPage({ viewport: { width: 1500, height: 1000 }, colorScheme: 'dark' });
      await lv.goto(pathToFileURL(targetPath).href); await lv.evaluate(() => document.fonts.ready); await lv.waitForTimeout(300); await lv.locator('[data-scale="act"]').click();
      await lv.evaluate(() => { const n = document.querySelector('.doc-nav'); if (n) n.style.display = 'none'; });
      const fr = lv.locator('[data-frame="9.C-1440-new"] .am-main, [data-frame="9.C-1440-new"] .am3').first(); await fr.scrollIntoViewIfNeeded();
      // start the strip when a packet is in flight
      for (let i = 0; i < 60; i++) { if (await lv.locator('[data-frame="9.C-1440-new"] .am3-sig .head').count()) break; await lv.waitForTimeout(100); }
      const shots = []; for (let i = 0; i < 6; i++) { shots.push((await lv.locator('[data-frame="9.C-1440-new"] .am3').screenshot()).toString('base64')); await lv.waitForTimeout(500); }
      await lv.setContent(`<body style="margin:0;background:#000;color:#d4868b;font:12px monospace"><div id="s" style="display:grid;grid-template-columns:repeat(2,max-content);gap:10px;padding:14px;width:max-content"><div style="grid-column:1/-1;color:#f4eeee;font-weight:700;letter-spacing:.08em">C10 · C22 · D57 · D72 · THE AGENT MAP PLAYING ITS SAMPLE STREAM · SIX MOMENTS, ABOUT 0.7 s APART · A PACKET TAKES 1.2–2.8 s · 1440 × 900 · 17 AGENTS</div>${shots.map((b, i) => `<figure style="margin:0"><figcaption style="padding:0 0 4px">${i + 1} · +${(i * 0.7).toFixed(1)} s</figcaption><img src="data:image/png;base64,${b}" style="display:block;width:940px"></figure>`).join('')}</div></body>`);
      await lv.waitForTimeout(200);
      const out = join(outDir, 'agent-map-animated.png'); await lv.locator('#s').screenshot({ path: out }); summary.captures.push(out); await lv.close(); }
  }

  console.log(JSON.stringify(summary, null, 2));
} finally {
  await browser.close();
}
