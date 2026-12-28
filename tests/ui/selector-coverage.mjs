// R5 / PoD#3b selector reachability and dead-selector guard for ce-ui.css (v3.2.1).
//
// Usage:
//   node tests/ui/selector-coverage.mjs [--json] [--self-test]
//     [--css PATH] [--helpers PATH] [--agent-map PATH] [--icons PATH]
//     [--font-css PATH] [--extra-css CSS]
//
// Guarantees:
// - Zero dependency on external evidence trees; runs offline against a local loopback server
//   using OM Browser's Playwright engine modules and guarded contexts from tests/ui/harness.mjs.
// - Splits top-level comma-grouped selectors independently so a dead selector cannot hide
//   behind a live sibling in a grouped rule.
// - Strips only transient pointer/focus pseudo-classes and standard pseudo-elements, never
//   DOM states (:disabled, :checked, :empty, attributes, classes).
//   The static fixture covers native disabled switches.
// - Verifies all 69 retained selectors (73 CSS rule-selector instances).
//   through real CEUI helper calls, real CEAM AgentMap engine calls, the checker form, live
//   DOM states, and real document.startViewTransition() computed styles.
// - Fails whenever any selector in ce-ui.css matches neither approved synthetic frame markup
//   nor a helper/engine/kept-state fixture.

import { readFileSync } from 'node:fs';
import { createServer } from 'node:http';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  assertLoopbackUrl,
  attachPageDiagnostics,
  CARRIED_AGENT_MAP,
  chromiumExecutable,
  createGuardedContext,
  loadPlaywright,
  STATIC_DIR,
} from './harness.mjs';

export const HERE = dirname(fileURLToPath(import.meta.url));
export const SPEC_PATH = join(HERE, 'selector-coverage.json');
export const FIXTURE_HTML_PATH = join(HERE, 'fixtures', 'selector-states.html');
export const STATES_MODULE_PATH = join(HERE, 'selector-states.mjs');

export const VIEW_TRANSITION_SELECTORS = Object.freeze(new Set([
  '::view-transition-old(root)',
  '::view-transition-new(root)',
  '::view-transition-group(*)',
  '::view-transition-old(*)',
  '::view-transition-new(*)',
]));

const UNIVERSAL_BARE_PSEUDOS = Object.freeze(new Set([
  '::before',
  '::after',
  '::selection',
  ':before',
  ':after',
  ':focus-visible',
  ':focus',
  ':hover',
  ':active',
]));

const KNOWN_PSEUDO_ELEMENTS_RE = /::(?:-webkit-scrollbar-(?:track|thumb|corner|button)|-webkit-scrollbar|-webkit-search-(?:cancel-button|decoration)|-webkit-details-marker|-webkit-slider-runnable-track|-webkit-slider-thumb|placeholder|first-line|first-letter|selection|backdrop|marker|before|after)(?![a-zA-Z0-9-])/g;
const LEGACY_PSEUDO_ELEMENTS_RE = /(?<!:):(?:first-line|first-letter|before|after)(?![a-zA-Z0-9-])/g;
const TRANSIENT_PSEUDO_CLASSES_RE = /(?<!:):(?:focus-visible|focus-within|active|hover|focus)(?![a-zA-Z0-9-])/g;

export function loadCoverageSpec(specPath = SPEC_PATH) {
  return JSON.parse(readFileSync(specPath, 'utf8'));
}

/**
 * Splits a CSS selector list on top-level commas only, preserving commas inside
 * functional pseudo-classes (:is, :where, :not, :has), attribute brackets, and quotes.
 */
export function splitSelectorList(selectorText) {
  const out = [];
  let cur = '';
  let parenDepth = 0;
  let bracketDepth = 0;
  let quote = null;
  for (let i = 0; i < selectorText.length; i++) {
    const ch = selectorText[i];
    if (quote) {
      cur += ch;
      if (ch === '\\' && i + 1 < selectorText.length) {
        cur += selectorText[++i];
      } else if (ch === quote) {
        quote = null;
      }
      continue;
    }
    if (ch === '"' || ch === "'") {
      quote = ch;
      cur += ch;
      continue;
    }
    if (ch === '(') parenDepth++;
    else if (ch === ')') parenDepth--;
    else if (ch === '[') bracketDepth++;
    else if (ch === ']') bracketDepth--;
    else if (ch === ',' && parenDepth === 0 && bracketDepth === 0) {
      const part = cur.trim();
      if (part) out.push(part);
      cur = '';
      continue;
    }
    cur += ch;
  }
  const tail = cur.trim();
  if (tail) out.push(tail);
  return out;
}

/**
 * Normalizes a single CSS selector (already split from any top-level comma list) into
 * its matchable form without stripping structural or DOM-state pseudo-classes.
 */
export function normalizeSelectorForMatch(rawSelector) {
  const raw = String(rawSelector || '').trim();
  if (!raw) return { kind: 'invalid', query: null, raw };
  if (VIEW_TRANSITION_SELECTORS.has(raw)) {
    return { kind: 'view_transition', query: null, raw };
  }
  if (UNIVERSAL_BARE_PSEUDOS.has(raw)) {
    return { kind: 'universal_pseudo', query: '*', raw };
  }
  let s = raw
    // :visited is deliberately unqueryable. :has(:focus-visible) still
    // requires a descendant even when stripping the transient focus state.
    .replace(/:has\(:focus-visible\)/g, ':has(*)')
    .replace(/:visited\b/g, ':any-link')
    .replace(KNOWN_PSEUDO_ELEMENTS_RE, '')
    .replace(LEGACY_PSEUDO_ELEMENTS_RE, '')
    .replace(TRANSIENT_PSEUDO_CLASSES_RE, '')
    .trim();
  // Descendant combinator followed only by a stripped pseudo-element, e.g. "[data-frame][data-rest] ::before".
  if (s && /[\s>+~]$/.test(s)) {
    s = s.replace(/[\s>+~]+$/, '').trim();
  }
  if (!s) {
    return { kind: 'invalid_bare_pseudo', query: null, raw };
  }
  // Reject unknown pseudo-elements that survived stripping (e.g. .foo::unknown).
  if (s.includes('::')) {
    return { kind: 'unknown_pseudo_element', query: null, raw };
  }
  return { kind: 'dom', query: s, raw };
}

async function startFixtureServer({
  cssText,
  helpersText,
  agentMapText,
  iconsText,
  fontCssText,
  fixtureHtml,
  statesModuleText,
}) {
  const htmlWithIcons = fixtureHtml.replace('<div id="icons-host"></div>', `<div id="icons-host">${iconsText}</div>`);
  const server = createServer((req, res) => {
    const pathname = new URL(req.url || '/', 'http://127.0.0.1').pathname;
    const send = (status, ct, body) => {
      res.writeHead(status, { 'Content-Type': ct, 'Cache-Control': 'no-store' });
      res.end(body);
    };
    if (pathname === '/fixtures/selector-states.html') {
      return send(200, 'text/html; charset=utf-8', htmlWithIcons);
    }
    if (pathname === '/static/ce-ui.css') {
      return send(200, 'text/css; charset=utf-8', cssText);
    }
    if (pathname === '/static/ce-font.css') {
      return send(200, 'text/css; charset=utf-8', fontCssText);
    }
    if (pathname === '/static/ce-ui.js') {
      return send(200, 'text/javascript; charset=utf-8', helpersText);
    }
    if (pathname === '/static/ce-agent-map.js') {
      return send(200, 'text/javascript; charset=utf-8', agentMapText);
    }
    if (pathname === '/ui/selector-states.mjs') {
      return send(200, 'text/javascript; charset=utf-8', statesModuleText);
    }
    if (pathname.startsWith('/static/fonts/')) {
      const fontName = pathname.slice('/static/fonts/'.length);
      if (fontName && !fontName.includes('..') && !fontName.includes('/')) {
        try {
          return send(200, 'font/woff2', readFileSync(join(STATIC_DIR, 'fonts', fontName)));
        } catch {
          return send(404, 'text/plain', 'Not found\n');
        }
      }
    }
    if (pathname === '/favicon.ico') {
      res.writeHead(204);
      return res.end();
    }
    return send(404, 'text/plain', 'Not found\n');
  });

  await new Promise((resolveListen, rejectListen) => {
    server.once('error', rejectListen);
    server.listen(0, '127.0.0.1', () => resolveListen());
  });
  const addr = server.address();
  return {
    baseUrl: `http://127.0.0.1:${addr.port}`,
    close: () => new Promise(r => {
      server.closeAllConnections?.();
      server.close(() => r());
    }),
  };
}

/**
 * Runs the full R5 / PoD#3b selector reachability and dead-selector check in Chromium.
 */
export async function runSelectorCoverage({
  cssPath = join(STATIC_DIR, 'ce-ui.css'),
  helpersPath = join(STATIC_DIR, 'ce-ui.js'),
  agentMapPath = CARRIED_AGENT_MAP,
  iconsPath = join(STATIC_DIR, 'ce-icons.svg'),
  fontCssPath = join(STATIC_DIR, 'ce-font.css'),
  fixtureHtmlPath = FIXTURE_HTML_PATH,
  statesModulePath = STATES_MODULE_PATH,
  specPath = SPEC_PATH,
  extraCss = '',
  browser = null,
  env = process.env,
  checkExpectedCounts = !extraCss,
} = {}) {
  const spec = loadCoverageSpec(specPath);
  const baseCssText = readFileSync(cssPath, 'utf8');
  const cssText = extraCss ? `${baseCssText}\n${extraCss}\n` : baseCssText;
  const helpersText = readFileSync(helpersPath, 'utf8');
  const agentMapText = readFileSync(agentMapPath, 'utf8');
  const iconsText = readFileSync(iconsPath, 'utf8');
  const fontCssText = readFileSync(fontCssPath, 'utf8');
  const fixtureHtml = readFileSync(fixtureHtmlPath, 'utf8');
  const statesModuleText = readFileSync(statesModulePath, 'utf8');

  const srv = await startFixtureServer({
    cssText,
    helpersText,
    agentMapText,
    iconsText,
    fontCssText,
    fixtureHtml,
    statesModuleText,
  });

  let ownBrowser = false;
  let activeBrowser = browser;
  try {
    if (!activeBrowser) {
      const { chromium } = loadPlaywright(env);
      activeBrowser = await chromium.launch({ executablePath: chromiumExecutable(env) });
      ownBrowser = true;
    }

    const allowedOrigin = assertLoopbackUrl(srv.baseUrl, 'selector coverage server').origin;
    const originViolations = [];
    const ctx = await createGuardedContext(
      activeBrowser,
      allowedOrigin,
      { viewport: { width: 1440, height: 900 }, colorScheme: 'dark', reducedMotion: 'no-preference' },
      { onViolation: msg => originViolations.push(msg) },
    );

    try {
      const page = await ctx.newPage();
      const diag = attachPageDiagnostics(page, { originViolations });
      await page.goto(`${srv.baseUrl}/fixtures/selector-states.html`, { waitUntil: 'load', timeout: 30000 });
      await page.evaluate(() => document.fonts.ready);

      // Step 1: Extract every CSSStyleRule from ce-ui.css via browser CSSOM.
      const extracted = await page.evaluate(() => {
        const targetSheet = [...document.styleSheets].find(s => s.href && s.href.endsWith('/static/ce-ui.css'));
        if (!targetSheet) throw new Error('ce-ui.css stylesheet not loaded');
        const rules = [];
        const nested = [];
        function walk(list) {
          for (const r of list) {
            if (r.type === CSSRule.STYLE_RULE) {
              rules.push(r.selectorText);
              for (const child of r.cssRules) {
                if ('selectorText' in child || 'cssRules' in child) {
                  nested.push({ selector: child.selectorText ?? child.cssText, parent: r.selectorText });
                }
              }
            } else if (r.cssRules && r.type !== CSSRule.KEYFRAMES_RULE) {
              walk(r.cssRules);
            }
          }
        }
        walk(targetSheet.cssRules);
        return { rules, nested };
      });

      const selectorCounts = new Map();
      let selectorInstances = 0;
      for (const rule of extracted.rules) {
        const parts = splitSelectorList(rule);
        selectorInstances += parts.length;
        for (const part of parts) {
          selectorCounts.set(part, (selectorCounts.get(part) || 0) + 1);
        }
      }
      const uniqueSelectors = [...selectorCounts.keys()];

      // Prepare normalized forms in Node (single source of truth for normalization).
      const normalizedEntries = uniqueSelectors.map(raw => ({
        raw,
        instances: selectorCounts.get(raw),
        ...normalizeSelectorForMatch(raw),
      }));
      const keptEntries = spec.kept.map(entry => ({
        ...entry,
        norm: normalizeSelectorForMatch(entry.selector),
        actualCssInstances: selectorCounts.get(entry.selector) || 0,
      }));
      const extraDomEntries = (spec.reportAudit.extraDomStateSelectors || []).map(entry => ({
        ...entry,
        norm: normalizeSelectorForMatch(entry.selector),
        actualCssInstances: selectorCounts.get(entry.selector) || 0,
      }));

      // Verify required v3.2.1 helper and engine exports are present before mounting states.
      const missingExports = await page.evaluate(() => {
        const requiredUi = [
          'raw', 'esc', 'url', 'rm', 'repo', 'badge', 'wbTabs', 'topBar', 'barChart',
          'stackBar', 'listRow', 'listRows', 'thumb', 'docEditor', 'timeline',
          'range2', 'range2Sync', 'choice', 'toolbar', 'btnIc', 'money', 'moneyBars',
          'lightbox', 'versionRow', 'latMeter', 'latStrip', 'latChip', 'ic', 'sg',
        ];
        const missing = [];
        for (const name of requiredUi) {
          if (typeof window.CEUI?.[name] !== 'function') missing.push(`CEUI.${name}`);
        }
        if (typeof window.CEAM?.AgentMap !== 'function') missing.push('CEAM.AgentMap');
        if (typeof window.CEAM?.amMeasure !== 'function') missing.push('CEAM.amMeasure');
        return missing;
      });
      if (missingExports.length) {
        const fault = `missing v3.2.1 runtime exports (${missingExports.length}): ${missingExports.slice(0, 12).join(', ')}`;
        return {
          ok: false,
          css: {
            styleRules: extracted.rules.length,
            selectorInstances,
            uniqueSelectors: uniqueSelectors.length,
            matchedByKind: { dom: 0, universal_pseudo: 0, view_transition: 0 },
            unmatchedCount: uniqueSelectors.length,
            unmatchedSelectors: [],
          },
          kept: {
            uniqueTotal: spec.kept.length,
            instanceTotal: spec.reportAudit.claimedTotal,
            byKindUnique: spec.reportAudit.uniqueByKind,
            byKindInstances: spec.reportAudit.claimedByKind,
            domMatched: 0,
            viewTransitionMatched: 0,
            pillOutObservedViaTimer: false,
            unmatched: [],
            leakedIntoApproved: [],
            extraDomStatesTotal: extraDomEntries.length,
            extraDomUnmatched: [],
          },
          viewTransition: { normal: null, reduced: null, faults: [] },
          diagnostics: diag.all(),
          faults: [fault],
        };
      }

      // Step 2: Mount ONLY #helper-gallery first to verify kept-state isolation:
      // none of the kept selectors may match #approved-frames + #helper-gallery alone.
      const preKept = await page.evaluate(async ({ keptEntries, extraDomEntries }) => {
        const mod = await import('/ui/selector-states.mjs');
        mod.mountHelperGallery(document.getElementById('helper-gallery'));
        const leakedIntoApproved = [];
        for (const k of [...keptEntries, ...extraDomEntries]) {
          if (k.norm.kind !== 'dom') continue;
          try {
            if (document.querySelector(k.norm.query)) {
              leakedIntoApproved.push(k.selector);
            }
          } catch {
            // Invalid selector syntax handled in full check below.
          }
        }
        return { leakedIntoApproved };
      }, { keptEntries, extraDomEntries });

      // Step 3: Mount #kept-states via real CEUI helpers, real CEAM AgentMap calls,
      // checker form, and runtime DOM states; verify every kept selector inside its own state.
      const postKept = await page.evaluate(async ({ keptEntries, extraDomEntries, normalizedEntries, nested }) => {
        const mod = await import('/ui/selector-states.mjs');
        const keptHost = document.getElementById('kept-states');
        const keptMeta = await mod.mountKeptStates(keptHost);

        const keptUnmatched = [];
        const keptMatched = [];
        for (const k of keptEntries) {
          if (k.norm.kind === 'view_transition') continue;
          const scope = k.selector.startsWith(':root')
            ? document
            : keptHost.querySelector(`[data-kept-state="${k.stateId}"]`);
          let matched = false;
          let error = null;
          if (!scope) {
            error = `missing data-kept-state="${k.stateId}"`;
          } else if (k.norm.kind !== 'dom') {
            error = `unexpected selector normalization kind: ${k.norm.kind}`;
          } else {
            try {
              matched = Boolean(scope.querySelector(k.norm.query));
            } catch (e) {
              error = String(e?.message || e);
            }
          }
          if (matched) keptMatched.push(k.selector);
          else keptUnmatched.push({ selector: k.selector, stateId: k.stateId, query: k.norm.query, error });
        }

        const extraDomUnmatched = [];
        for (const ex of extraDomEntries) {
          const scope = keptHost.querySelector(`[data-kept-state="${ex.stateId}"]`);
          const ok = Boolean(scope && ex.norm.kind === 'dom' && scope.querySelector(ex.norm.query));
          if (!ok) extraDomUnmatched.push({ selector: ex.selector, stateId: ex.stateId });
        }

        // Verify :root[data-am-play="on"] selectors do NOT match when data-am-play is absent.
        const playGuardLeaks = [];
        delete document.documentElement.dataset.amPlay;
        for (const k of keptEntries) {
          if (!k.selector.startsWith(':root[data-am-play="on"]')) continue;
          if (document.querySelector(k.norm.query)) playGuardLeaks.push(k.selector);
        }
        document.documentElement.dataset.amPlay = 'on';

        // Step 4: Full ce-ui.css reachability guard across the entire mounted page.
        const unmatchedSelectors = nested.map(({ selector, parent }) => ({
          selector, reason: `unsupported CSS nesting under ${parent}`,
        }));
        const matchedCountByKind = { dom: 0, universal_pseudo: 0, view_transition: 0 };
        for (const item of normalizedEntries) {
          if (item.kind === 'view_transition') {
            matchedCountByKind.view_transition++;
            continue;
          }
          if (item.kind === 'universal_pseudo') {
            if (document.querySelector('*')) matchedCountByKind.universal_pseudo++;
            else unmatchedSelectors.push({ selector: item.raw, reason: 'no document elements' });
            continue;
          }
          if (item.kind !== 'dom' || !item.query) {
            unmatchedSelectors.push({ selector: item.raw, reason: item.kind });
            continue;
          }
          try {
            if (document.querySelector(item.query)) {
              matchedCountByKind.dom++;
            } else {
              unmatchedSelectors.push({ selector: item.raw, query: item.query, reason: 'no-match' });
            }
          } catch (e) {
            unmatchedSelectors.push({ selector: item.raw, query: item.query, reason: `query-error: ${e?.message || e}` });
          }
        }

        return {
          keptMeta,
          keptMatchedCount: keptMatched.length,
          keptUnmatched,
          extraDomUnmatched,
          playGuardLeaks,
          unmatchedSelectors,
          matchedCountByKind,
        };
      }, { keptEntries, extraDomEntries, normalizedEntries, nested: extracted.nested });

      // Step 5: Real View Transitions API verification for the 5 ::view-transition-* kept selectors.
      const runViewTransitionProbe = async () => page.evaluate(async () => {
        if (typeof document.startViewTransition !== 'function') {
          return { supported: false };
        }
        const marker = document.getElementById('vt-probe-node') || (() => {
          const d = document.createElement('div');
          d.id = 'vt-probe-node';
          d.textContent = '0';
          document.body.append(d);
          return d;
        })();
        const vt = document.startViewTransition(() => {
          marker.textContent = String(Number(marker.textContent || '0') + 1);
        });
        await vt.ready;
        const read = pseudo => {
          const cs = getComputedStyle(document.documentElement, pseudo);
          return { animationDuration: cs.animationDuration, animationName: cs.animationName };
        };
        const styles = {
          oldRoot: read('::view-transition-old(root)'),
          newRoot: read('::view-transition-new(root)'),
          groupRoot: read('::view-transition-group(root)'),
        };
        await vt.finished;
        return { supported: true, styles };
      });

      const vtNormal = await runViewTransitionProbe();
      await page.emulateMedia({ reducedMotion: 'reduce' });
      const vtReduced = await runViewTransitionProbe();
      await page.emulateMedia({ reducedMotion: 'no-preference' });

      const vtFaults = [];
      if (!vtNormal.supported || !vtReduced.supported) {
        vtFaults.push('document.startViewTransition is not available in Chromium');
      } else {
        if (vtNormal.styles.oldRoot.animationDuration !== '0.15s') {
          vtFaults.push(`::view-transition-old(root) duration=${vtNormal.styles.oldRoot.animationDuration} (expected 0.15s)`);
        }
        if (vtNormal.styles.newRoot.animationDuration !== '0.15s') {
          vtFaults.push(`::view-transition-new(root) duration=${vtNormal.styles.newRoot.animationDuration} (expected 0.15s)`);
        }
        if (vtReduced.styles.groupRoot.animationName !== 'none') {
          vtFaults.push(`::view-transition-group(*) reduced-motion animationName=${vtReduced.styles.groupRoot.animationName} (expected none)`);
        }
        if (vtReduced.styles.oldRoot.animationName !== 'none') {
          vtFaults.push(`::view-transition-old(*) reduced-motion animationName=${vtReduced.styles.oldRoot.animationName} (expected none)`);
        }
        if (vtReduced.styles.newRoot.animationName !== 'none') {
          vtFaults.push(`::view-transition-new(*) reduced-motion animationName=${vtReduced.styles.newRoot.animationName} (expected none)`);
        }
      }

  // Step 6: Reconcile report audit counts and CSS instances for all 69 retained selectors.
      const keptInstanceFaults = [];
      let keptUniqueTotal = 0;
      let keptInstanceTotal = 0;
      const keptByKindUnique = { helper_arg: 0, checker_form: 0, runtime_state: 0 };
      const keptByKindInstances = { helper_arg: 0, checker_form: 0, runtime_state: 0 };
      for (const k of keptEntries) {
        keptUniqueTotal++;
        keptInstanceTotal += k.actualCssInstances;
        keptByKindUnique[k.kind] = (keptByKindUnique[k.kind] || 0) + 1;
        keptByKindInstances[k.kind] = (keptByKindInstances[k.kind] || 0) + k.actualCssInstances;
        if (k.actualCssInstances !== k.cssInstances) {
          keptInstanceFaults.push(`${k.selector}: CSS instances=${k.actualCssInstances} (expected ${k.cssInstances})`);
        }
      }

      const countFaults = [];
      if (checkExpectedCounts && spec.expectedCssCounts) {
        if (extracted.rules.length !== spec.expectedCssCounts.styleRules) {
          countFaults.push(`styleRules=${extracted.rules.length} (expected ${spec.expectedCssCounts.styleRules})`);
        }
        if (selectorInstances !== spec.expectedCssCounts.selectorInstances) {
          countFaults.push(`selectorInstances=${selectorInstances} (expected ${spec.expectedCssCounts.selectorInstances})`);
        }
        if (uniqueSelectors.length !== spec.expectedCssCounts.uniqueSelectors) {
          countFaults.push(`uniqueSelectors=${uniqueSelectors.length} (expected ${spec.expectedCssCounts.uniqueSelectors})`);
        }
      }
      if (keptUniqueTotal !== spec.reportAudit.uniqueTotal) {
        countFaults.push(`keptUniqueTotal=${keptUniqueTotal} (expected ${spec.reportAudit.uniqueTotal})`);
      }
      if (keptInstanceTotal !== spec.reportAudit.claimedTotal) {
        countFaults.push(`keptInstanceTotal=${keptInstanceTotal} (expected ${spec.reportAudit.claimedTotal})`);
      }

      const diagnostics = diag.all();
      const faults = [];
      if (diagnostics.length) faults.push(`page diagnostics: ${diagnostics.join('; ')}`);
      if (preKept.leakedIntoApproved.length) {
        faults.push(`kept selectors leaked into approved/gallery markup: ${preKept.leakedIntoApproved.join(', ')}`);
      }
      if (postKept.keptUnmatched.length) {
        faults.push(`unmatched kept selectors (${postKept.keptUnmatched.length}): ${postKept.keptUnmatched.map(x => x.selector).join(', ')}`);
      }
      if (postKept.extraDomUnmatched.length) {
        faults.push(`unmatched extra DOM-state selectors: ${postKept.extraDomUnmatched.map(x => x.selector).join(', ')}`);
      }
      if (!postKept.keptMeta?.pillOutObservedViaTimer) {
        faults.push('AgentMap.pill stay timer did not transition .am3-pill into .is-out');
      }
      if (postKept.playGuardLeaks.length) {
        faults.push(`data-am-play="on" selectors matched without attribute: ${postKept.playGuardLeaks.join(', ')}`);
      }
      if (vtFaults.length) faults.push(`view-transition faults: ${vtFaults.join('; ')}`);
      if (keptInstanceFaults.length) faults.push(`kept CSS instance mismatches: ${keptInstanceFaults.join('; ')}`);
      if (countFaults.length) faults.push(`count mismatches: ${countFaults.join('; ')}`);
      if (postKept.unmatchedSelectors.length) {
        faults.push(`unmatched ce-ui.css selectors (${postKept.unmatchedSelectors.length}): ${postKept.unmatchedSelectors.map(x => x.selector).slice(0, 20).join(', ')}`);
      }

      return {
        ok: faults.length === 0,
        css: {
          styleRules: extracted.rules.length,
          selectorInstances,
          uniqueSelectors: uniqueSelectors.length,
          matchedByKind: postKept.matchedCountByKind,
          unmatchedCount: postKept.unmatchedSelectors.length,
          unmatchedSelectors: postKept.unmatchedSelectors,
        },
        kept: {
          uniqueTotal: keptUniqueTotal,
          instanceTotal: keptInstanceTotal,
          byKindUnique: keptByKindUnique,
          byKindInstances: keptByKindInstances,
          domMatched: postKept.keptMatchedCount,
          viewTransitionMatched: vtFaults.length === 0 ? VIEW_TRANSITION_SELECTORS.size : 0,
          pillOutObservedViaTimer: Boolean(postKept.keptMeta?.pillOutObservedViaTimer),
          unmatched: postKept.keptUnmatched,
          leakedIntoApproved: preKept.leakedIntoApproved,
          extraDomStatesTotal: extraDomEntries.length,
          extraDomUnmatched: postKept.extraDomUnmatched,
        },
        viewTransition: { normal: vtNormal, reduced: vtReduced, faults: vtFaults },
        diagnostics,
        faults,
      };
    } finally {
      await ctx.close();
    }
  } finally {
    await srv.close();
    if (ownBrowser && activeBrowser) {
      await activeBrowser.close();
    }
  }
}

export const NEGATIVE_PROBES = Object.freeze([
  {
    name: 'standalone_dead',
    css: '.ce-never-used-selector { color: var(--danger); }',
    expectUnmatched: '.ce-never-used-selector',
  },
  {
    name: 'grouped_dead_sibling',
    css: '.btn, .ce-never-used-grouped { color: var(--danger); }',
    expectUnmatched: '.ce-never-used-grouped',
  },
  {
    name: 'hover_pseudo_dead_host',
    css: '.ce-never-used-hover:hover { color: var(--danger); }',
    expectUnmatched: '.ce-never-used-hover:hover',
  },
  {
    name: 'pseudo_element_dead_host',
    css: '.ce-never-used-after::after { content: ""; }',
    expectUnmatched: '.ce-never-used-after::after',
  },
  {
    name: 'attribute_state_dead',
    css: '.btn[data-ce-never-used="1"] { color: var(--danger); }',
    expectUnmatched: '.btn[data-ce-never-used="1"]',
  },
  {
    name: 'disabled_state_dead',
    css: '.btn.ce-never-used-dis:disabled { opacity: 0.5; }',
    expectUnmatched: '.btn.ce-never-used-dis:disabled',
  },
  {
    name: 'link_state_on_non_link',
    css: 'div:any-link { color: var(--danger); }',
    expectUnmatched: 'div:any-link',
  },
  {
    name: 'media_nested_dead',
    css: '@media (prefers-reduced-motion: reduce) { .ce-never-used-media { animation: none; } }',
    expectUnmatched: '.ce-never-used-media',
  },
  {
    name: 'container_nested_dead',
    css: '@container vp (max-width: 599px) { .btn, .ce-never-used-container { display: block; } }',
    expectUnmatched: '.ce-never-used-container',
  },
  {
    name: 'style_rule_nested_dead',
    css: '.btn { &.ce-never-used-nested { color: var(--danger); } }',
    expectUnmatched: '&.ce-never-used-nested',
  },
  {
    name: 'unlisted_pseudo_element_dead',
    css: '.btn::file-selector-button { color: var(--danger); }',
    expectUnmatched: '.btn::file-selector-button',
  },
]);

/**
 * Proves that injecting never-used selectors (standalone, grouped, state-pseudo,
 * pseudo-element, attribute, :disabled, and @media-nested) fails the guard and
 * reports the exact dead selector.
 */
export async function runNegativeDeadSelectorProbes(options = {}) {
  let ownBrowser = false;
  let activeBrowser = options.browser || null;
  try {
    if (!activeBrowser) {
      const { chromium } = loadPlaywright(options.env || process.env);
      activeBrowser = await chromium.launch({ executablePath: chromiumExecutable(options.env || process.env) });
      ownBrowser = true;
    }
    const probes = [];
    for (const p of NEGATIVE_PROBES) {
      const res = await runSelectorCoverage({
        ...options,
        browser: activeBrowser,
        extraCss: p.css,
        checkExpectedCounts: false,
      });
      const unmatchedNames = res.css.unmatchedSelectors.map(x => x.selector);
      const caught = !res.ok && unmatchedNames.length === 1 && unmatchedNames[0] === p.expectUnmatched;
      probes.push({
        name: p.name,
        expectUnmatched: p.expectUnmatched,
        caught,
        unmatched: unmatchedNames,
      });
    }
    return {
      ok: probes.every(p => p.caught),
      probes,
    };
  } finally {
    if (ownBrowser && activeBrowser) {
      await activeBrowser.close();
    }
  }
}

function parseCliArgs(argv) {
  const opts = { json: false, selfTest: false };
  const valueFlags = {
    '--css': 'cssPath',
    '--helpers': 'helpersPath',
    '--agent-map': 'agentMapPath',
    '--icons': 'iconsPath',
    '--font-css': 'fontCssPath',
    '--fixture': 'fixtureHtmlPath',
    '--spec': 'specPath',
    '--extra-css': 'extraCss',
  };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === '--json') { opts.json = true; continue; }
    if (a === '--self-test') { opts.selfTest = true; continue; }
    if (a === '--help' || a === '-h') { opts.help = true; continue; }
    if (Object.prototype.hasOwnProperty.call(valueFlags, a)) {
      const val = argv[++i];
      if (val === undefined) throw new Error(`Missing value for ${a}`);
      opts[valueFlags[a]] = a === '--extra-css' ? val : resolve(val);
      continue;
    }
    throw new Error(`Unknown argument: ${a}`);
  }
  return opts;
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  let opts;
  try {
    opts = parseCliArgs(process.argv.slice(2));
  } catch (err) {
    console.error(err.message);
    process.exit(2);
  }
  if (opts.help) {
    console.log(
      'usage: node tests/ui/selector-coverage.mjs [--json] [--self-test] '
      + '[--css PATH] [--helpers PATH] [--agent-map PATH] [--icons PATH] [--font-css PATH] [--extra-css CSS]',
    );
    process.exit(0);
  }

  const { chromium } = loadPlaywright(process.env);
  const browser = await chromium.launch({ executablePath: chromiumExecutable(process.env) });
  try {
    const coverage = await runSelectorCoverage({ ...opts, browser });
    let negative = null;
    if (opts.selfTest) {
      negative = await runNegativeDeadSelectorProbes({ ...opts, browser });
    }
    const ok = coverage.ok && (!negative || negative.ok);
    const payload = opts.selfTest ? { ok, coverage, negative } : coverage;
    if (opts.json) {
      console.log(JSON.stringify(payload, null, 2));
    } else {
      console.log(
        `selector-coverage: ${ok ? 'PASS' : 'FAIL'} `
        + `(rules=${coverage.css.styleRules}, instances=${coverage.css.selectorInstances}, `
        + `unique=${coverage.css.uniqueSelectors}, unmatched=${coverage.css.unmatchedCount}, `
        + `kept=${coverage.kept.domMatched + coverage.kept.viewTransitionMatched}/${coverage.kept.uniqueTotal} unique `
        + `= ${coverage.kept.instanceTotal} instances`
        + (negative ? `, negativeProbes=${negative.probes.filter(p => p.caught).length}/${negative.probes.length}` : '')
        + ')',
      );
      if (!coverage.ok) {
        for (const f of coverage.faults) console.error('  FAULT:', f);
      }
      if (negative && !negative.ok) {
        for (const p of negative.probes.filter(x => !x.caught)) {
          console.error(`  NEGATIVE PROBE FAILED (${p.name}): expected [${p.expectUnmatched}], got ${JSON.stringify(p.unmatched)}`);
        }
      }
    }
    process.exitCode = ok ? 0 : 1;
  } finally {
    await browser.close();
  }
}
