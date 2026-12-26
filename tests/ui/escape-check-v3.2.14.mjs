// Escape check v3.2.3: escape-check.mjs (v3.2.1, unchanged) with one change. From v3.2.3 the shared files hold no HTML-string
// sink: the engine turns its markup into nodes only through the function the page passes to CEUI.useSink(fn). This check passes
// the deck's sink (an empty copy of the context element parses the markup), counts its calls, and runs everything else as before.
// Used by layout-check-v3.2.3.mjs.
//
// (the v3.2.1 header follows)
// Escape check (v3.2.1): no helper and no engine template lets an argument become markup.
//
// The rule the helpers follow: a string argument is text. It is written through esc(), in text and in attribute values. Markup
// that is meant is passed as raw(html). A list of attributes is taken only as raw(). An address goes through url().
//
// The check loads the shared helpers and the Agent Map engine on an empty page, takes one real call of every exported helper
// (escape-calls.json, recorded from the deck) and repeats it once for every argument and every hostile value: that one argument
// is replaced, the others stay real. The result is parsed as HTML; it fails when the hostile value arrived as an element, as an
// attribute, or as a script address. An argument a caller marked raw() is also replaced by the plain hostile string: unmarked,
// it must be escaped like any text. A call that throws on a hostile value wrote nothing and is counted, not failed.
// The Agent Map is drawn from its sample with every free-text field hostile, and an event with a hostile text is landed on it.
import { existsSync, readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const here = dirname(fileURLToPath(import.meta.url));
export const HOSTILE = [
  '<b class="xp" data-xp="1">x</b>"&\'',
  '" data-xp="1" x="',
  "' data-xp='1' x='",
  '"><img src=x onerror=1 data-xp>',
  'javascript:alert(1)',
];

// runs in the page
export const EXTRA_3213 = [
  ['tabStrip', ['Project views', [['files', 'Files', 'file', '2'], ['steps', 'Steps', 'steps', '4']], 'files', '', '200%']],
];
export const EXTRA_3214 = [
  ['inboxList', [{ cards: [
    { kind: 'board', icon: 'steps', plan: 'os', sub: 'Steps', title: '#750 update Orca', age: '1h', href: '/steps/750' },
    { kind: 'card', icon: 'send', brand: 'telegram', plan: 'dev-renovation', title: '#716 accept Option A?', age: '1h 16m', href: '/steps/716', note: 'expires 22:00' },
    { kind: 'unknown_kind_key', icon: 'steps', plan: 'other-plan', sub: 'Sub', title: 'Unknown kind item', age: '5m', href: '/steps/other' },
  ], posts: [
    { kind: 'unknown_post_kind', plan: 'dev-renovation', title: 'Plan so far v15', sub: '1 question', age: '42m', href: '/files/evidence/plan.md' },
  ] }, 'inbox-3214']],
  ['copyBtn', [{ label: 'Copy command', text: 'omctl status', source: 'src-1', tip: 'Copy command' }]],
  ['copyBtn', [{ label: 'Copy address', text: 'https://dev.example.com', iconOnly: true, tip: 'Copy address' }]],
  ['scrollArea', [{ id: 'sa-1', label: 'Log lines', axis: 'both', cls: 'kit-box', body: { __raw: '<div>line 1</div>' } }]],
  ['scrollArea', [{ id: 'sa-2', label: 'Horizontal chips', axis: 'x', cls: 'kit-box', body: 'plain text' }]],
  ['wbTabs', ['usage', { live: true, counts: { work: 29, agents: 7, releases: null, steps: '30+', usage: 41, system: undefined, previews: 0 }, stepsWaiting: true, note: 'Live' }]],
  ['iss', ['#660 S1: top bar']],
];
function probe({ calls, extra = [], map, HOSTILE }) {
  const { raw } = window.CEUI, has = typeof raw === 'function';
  const LEAK = '[data-xp], b.xp, [onerror], [href^="javascript:" i], [src^="javascript:" i], [data-full^="javascript:" i], [xlink\\:href^="javascript:" i]';
  const revive = v => v && typeof v === 'object' ? (v.__raw !== undefined ? (has ? raw(v.__raw) : v.__raw) : v.__fn ? (n => String(n)) : Array.isArray(v) ? v.map(revive) : Object.fromEntries(Object.entries(v).map(([k, x]) => [k, revive(x)]))) : v;
  const leaves = (v, path = []) => typeof v === 'string' || typeof v === 'number' ? [path] : v && typeof v === 'object' ? (v.__raw !== undefined ? [path] : v.__fn ? [] : Object.entries(v).flatMap(([k, x]) => leaves(x, [...path, k]))) : [];
  const setAt = (root, path, val) => { const c = structuredClone(root); let o = c; for (let i = 0; i < path.length - 1; i++) o = o[path[i]]; o[path[path.length - 1]] = val; return c; };
  const leaks = html => { const t = document.createElement('template'); t.innerHTML = html; return !!t.content.querySelector(LEAK); };
  const out = { helpers: 0, markup: 0, calls: 0, threw: 0, leaks: [], skipped: [] };
  for (const [name, args] of [...Object.entries(calls), ...extra]) {
    const f = window.CEUI[name]; if (typeof f !== 'function' || ['raw', 'esc', 'url'].includes(name)) continue;
    out.helpers++;
    let real; try { real = f(...revive(args)); } catch (e) { out.skipped.push(`${name}: its recorded call throws (${String(e).slice(0, 60)})`); continue; }
    if (typeof real !== 'string' || !/<[a-z]/i.test(real)) continue;   // a helper that returns text or a number writes no markup
    if (leaks(real)) { out.leaks.push(`${name}: the recorded call itself holds a hostile mark`); continue; }
    out.markup++;
    for (const path of leaves(args)) for (const h of HOSTILE) {
      out.calls++; let res;
      try { res = f(...revive(setAt(args, path, h))); } catch (e) { out.threw++; continue; }
      if (typeof res === 'string' && leaks(res)) out.leaks.push(`${name}(${path.join('.')}) lets ${JSON.stringify(h).slice(0, 34)} through as markup`);
    }
  }
  // the three that carry the rule
  const { esc, url } = window.CEUI;
  for (const h of HOSTILE) { if (leaks(`<i title="${esc(h)}">${esc(h)}</i>`)) out.leaks.push(`esc lets ${JSON.stringify(h).slice(0, 34)} through`); }
  if (typeof url === 'function') {
    for (const bad of ['javascript:alert(1)', ' JaVaScRiPt:alert(1)', 'java\tscript:alert(1)', 'data:text/html,<script>1</script>', 'vbscript:x', '//evil.example/x', '\\\\evil.example\\x', '/\\evil.example']) if (url(bad) !== '#') out.leaks.push(`url() accepts ${JSON.stringify(bad)}`);
    for (const ok of ['/steps/750', '#/steps', 'file.png', '../a/b?c=1', 'https://example.org/a', 'http://example.org']) if (url(ok) !== ok) out.leaks.push(`url() changes the allowed address ${ok}`);
    if (url('data:image/png;base64,AAAA') !== '#' || url('data:image/png;base64,AAAA', true) === '#') out.leaks.push('url(): a data:image address is for a picture only');
  } else out.leaks.push('the helpers export no url()');
  if (!has) out.leaks.push('the helpers export no raw()');
  // Agent Map: every free-text field hostile
  if (window.CEAM && map) {
    const TEXT = new Set(['title', 'since', 'model', 'effort', 'issue', 'lastOut', 'reason', 'note', 'name', 'text', 'msg', 'words']);
    out.map = { fields: 0, draws: 0 };
    for (const h of HOSTILE) {
      const walk = v => Array.isArray(v) ? v.map(walk) : v && typeof v === 'object' ? Object.fromEntries(Object.entries(v).map(([k, x]) => [k, typeof x === 'string' && TEXT.has(k) ? (out.map.fields++, h) : walk(x)])) : v;
      const root = document.createElement('div'); root.style.cssText = 'width:1200px;height:800px'; document.body.append(root);
      try { const am = new window.CEAM.AgentMap(root, { data: walk(map) }); out.map.draws++;
        const ids = [...root.querySelectorAll('.am3-n[data-id]')].map(e => e.dataset.id); if (ids.length > 1 && am.pill) am.pill(ids[1], 'dispatch', h, 0, ids[0]);
        if (root.querySelector(LEAK)) out.leaks.push(`Agent Map: ${JSON.stringify(h).slice(0, 34)} in a text field arrives as markup`);
      } catch (e) { out.skipped.push(`Agent Map with ${JSON.stringify(h).slice(0, 20)}: ${String(e).slice(0, 80)}`); }
      root.remove();
    }
  }
  return out;
}

// v3.2.3 (item 10): every check runs through the site's own sink, CESite.nodes (kit/browser/ui/static/ce-site.js:321–325 at
// 2ef922f), byte for byte: one argument, a <template>, holder.content. The deck carries the same lines.
export const SITE_NODES = `    nodes(markup) {
      const holder = document.createElement('template');
      holder.innerHTML = markup;
      return holder.content;
    },`;
// the site's CESite object as far as the sink goes; .nodes is what the page passes to CEUI.useSink
export const SITE_SINK = `Object.freeze({\n${SITE_NODES}\n  }).nodes`;
// v3.2.6.1: a copy of escape-check-v3.2.3.mjs (pinned, unchanged) whose engine may come from another version than the helpers
const resolveShared = (ver, suffix) => {
  for (const v of [ver, 'v3.2.14', 'v3.2.13', 'v3.2.12', 'v3.2.11', 'v3.2.10', 'v3.2.9.1', 'v3.2.9', 'v3.2.8', 'v3.2.7.1', 'v3.2.7', 'v3.2.6.1', 'v3.2.6', 'v3.2.5', 'v3.2.4', 'v3.2.3']) {
    const p = join(here, 'shared', `${v}-${suffix}`);
    if (existsSync(p)) return p;
  }
  return join(here, 'shared', `${ver}-${suffix}`);
};
export async function escapeCheck(browser, version = 'v3.2.14', mapVersion = version) {
  const { helpers: calls, map } = JSON.parse(readFileSync(join(here, 'escape-calls.json'), 'utf8'));
  const page = await browser.newPage({ viewport: { width: 1400, height: 900 } }); const errors = []; page.on('pageerror', e => errors.push(String(e).slice(0, 200)));
  await page.setContent('<!DOCTYPE html><html><head><meta charset="utf-8"></head><body></body></html>');
  await page.addScriptTag({ path: resolveShared(version, 'helpers.js') });
  await page.addScriptTag({ content: `window.__sinkCalls = 0; window.__site = ${SITE_SINK}; window.CEUI.useSink(m => { window.__sinkCalls++; return window.__site(m); });` });
  await page.addScriptTag({ path: resolveShared(mapVersion, 'agent-map.js') });
  // v3.2.3 item 11: the recorded fleet (v3.2.1) has no unknown seat; two of its seats become unknown, one of them with the live map's
  // "state not recognised" in words, so the new state's words and its "last read" time are drawn with every hostile string too
  const set = (n, id, v) => { if (n.id === id) Object.assign(n, v); (n.kids || []).forEach(k => set(k, id, v)); };
  for (const z of ['analysts', 'scouts', 'leads']) for (const n of map[z] || []) { set(n, 'an-08', { st: 'unknown', words: 'state not recognised' }); set(n, 'sc-edge', { st: 'unknown' }); }
  const verGte = (a, b) => { const pa = String(a).replace(/^v/, '').split('.').map(Number), pb = String(b).replace(/^v/, '').split('.').map(Number); for (let i = 0; i < Math.max(pa.length, pb.length); i++) { const d = (pa[i] || 0) - (pb[i] || 0); if (d) return d > 0; } return true; };
  const extra = [...(verGte(version, 'v3.2.13') ? EXTRA_3213 : []), ...(verGte(version, 'v3.2.14') ? EXTRA_3214 : [])];
  const res = await page.evaluate(probe, { calls, extra, map, HOSTILE });
  const sinkCalls = await page.evaluate(() => window.__sinkCalls);
  await page.close();
  return { version, ...res, sinkCalls, errors };
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const require = createRequire(join(process.env.PLAYWRIGHT_SOURCE || process.cwd(), 'package.json'));
  const { chromium } = require('playwright-core');
  const browser = await chromium.launch({ executablePath: '/usr/bin/chromium' });
  const res = await escapeCheck(browser, process.argv[2] || 'v3.2.14', process.argv[3] || process.argv[2] || 'v3.2.14');
  await browser.close();
  console.log(JSON.stringify({ ...res, leaks: res.leaks.length }, null, 1));
  for (const l of res.leaks.slice(0, 60)) console.log(l);
  process.exit(res.leaks.length || res.errors.length || res.skipped.length || !res.map || res.map.draws < 5 || !res.sinkCalls ? 1 : 0);
}
