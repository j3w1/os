// align-check v3.2.14: updates checkbox calibration cell for SVG background-image tick (no ::after on input), excludes hidden inputs from TEXTFIELD, and calibrates the new check + arrow icons.
// align-check v3.2.3: align-check.mjs (v3.2.1, unchanged) without the parked CLI mark in the C26 calibration strip.
// (the v3.2.1 header follows)
// v3.2.5: a copy of align-check-v3.2.4.mjs; the one change is a touch text field's centre line (its padding box), marked v3.2.5.
// Alignment sweep for the custom components (DESIGNER-SPEC-3.1.1 C25 · D73, and the glyph sizes of C26 · D74).
// Used by layout-check.mjs.
//
// What it measures, in every frame, state and pointer size of the deck (and of any page that marks its screens with .vp[data-w]):
//   · text: the cap band of the line (baseline from the text's own rectangle, cap height from the face), not the element box;
//   · icons: getBBox through the screen matrix; status glyphs: their box, which is the cap height by construction;
//   · generated marks (::before, ::after): the browser's own box model, read over the DevTools protocol;
//   · a text field's value: the browser's own inner text line, read the same way.
// Each centre is compared with its control's centre line. Over 0.5 px is a fault that names the component, state, pointer and offset.
// It also judges the same line as a 1× screen draws it (whole pixels), checks that a control's box and where its content starts do not
// change between states, forces hover, pressed and focus on the kit and requires that nothing moves, and photographs a calibration
// strip to prove the model against real pixels.
import { createRequire } from 'node:module';
import { join, resolve } from 'node:path';
import { pathToFileURL, fileURLToPath } from 'node:url';

// C25 (D73) · runs in the page, at 1:1. Every custom component, every instance: the ink centre of each text run, icon and
// glyph against the control's centre line. Text ink = the cap band (baseline to cap height, where capitals and digits sit),
// taken from the laid-out baseline (Range) and the face's own cap height; icons = getBBox through the screen matrix;
// status glyphs = their box (the shape fills it; the calibration strip proves that in pixels).
const SWEEP = (opts = {}) => {
  const TOL = opts.tol ?? 0.5, PSEUDO = opts.pseudo || [], FIELDS = new Map((opts.fields || []).map(f => [f.i, f]));
  const COMPONENTS = [
    ['button', '.btn:not(.ibtn)'], ['icon button', '.ibtn'], ['brand button', '.brand-btn'], ['chip', '.chip'], ['segmented control', '.seg button'],
    ['tab', '.sub-tab'], ['top-bar link', '.utb-link'], ['select', '.t-sel-btn'], ['select option', '.t-sel-opt'], ['menu item', '.menu-item'],
    ['date field', '.t-date-box'], ['calendar day', '.t-date-day'], ['calendar arrow', '.t-date-nav'], ['calendar head', '.t-date-hd'],
    ['text field', 'input.inp'], ['switch', '.sw'], ['checkbox or radio', '.cbx'], ['status mark', '.st'], ['badge', '.badge'], ['git mark', '.git-sym'], ['kind mark', '.kind-inline'],
    ['latency row', '.lat-strip'], ['latency chip', '.lat-chip:not(.stack), .lat-chip.stack .lat-now'], ['toast', '.toast'], ['alert', '.alert'], ['disclosure', '.disc > summary'], ['version chip', '.ver-chip-btn'],
    // v3.2: the one-line parts of the new kit components (a list row itself is two lines; its end column and marks are swept here)
    ['since item', '.since-i'], ['route mark', '.rk'], ['timeline marker', '.tline-n'], ['stacked bar key', '.sbar-key li'], ['message state line', '.msg-meta'],
    ['row end', '.lrow-end:not(.col)'], ['row end line', '.lrow-e'], ['read-only note', '.doc-ro'], ['editor message', '.doc-msg'], ['amount', '.money'], ['inbox group', '.inbox-grp b'],
  ];
  const POP = '.t-sel-list, .t-date-cal, .menu, .tip, [hidden]';
  const STATE = /^(is-|st-)/;
  const cv = document.createElement('canvas').getContext('2d'), mcache = new Map();
  const fm = cs => { const key = `${cs.fontStyle} ${cs.fontWeight} ${cs.fontSize} ${cs.fontFamily}`; let m = mcache.get(key);
    if (!m) { cv.font = key; const a = cv.measureText('H'), fs = parseFloat(cs.fontSize); cv.font = `${cs.fontStyle} ${cs.fontWeight} 200px ${cs.fontFamily}`; const big = cv.measureText('H');
      m = { key, asc: Math.round(a.fontBoundingBoxAscent), desc: Math.round(a.fontBoundingBoxDescent), cap: big.actualBoundingBoxAscent * fs / 200 }; mcache.set(key, m); } return m; };
  const glyphInk = (cs, g) => { const k = parseFloat(cs.fontSize) / 200; cv.font = `${cs.fontStyle} ${cs.fontWeight} 200px ${cs.fontFamily}`; const a = cv.measureText(g); return { up: a.actualBoundingBoxAscent * k, down: a.actualBoundingBoxDescent * k }; };
  const vis = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0 && getComputedStyle(el).visibility !== 'hidden'; };
  const SEP = /^[·•|/–—:,.…]+$/;                       // separators are punctuation inside a line, not marks
  const SYMBOL = /^[^\p{L}\p{N}\s]+$/u;
  const rows = [], faults = [], skipped = {}, model = [], frac = { n: 0, of: 0 };
  const PBY = new Map(); for (const q of PSEUDO) (PBY.get(q.i) || PBY.set(q.i, []).get(q.i)).push(q);
  const SELS = COMPONENTS.map(c => c[1]).join(', ');
  const TEXTFIELD = 'input:not([type=checkbox]):not([type=radio]):not([type=range]):not([type=date]):not([type=hidden]):not(.t-date-native)';
  if (opts.mode === 'tag') { const out = []; let i = 0;
    for (const el of document.querySelectorAll('#app .vp ' + TEXTFIELD)) { if (el.closest('.am-v11, [hidden]') || !vis(el)) continue; el.dataset.c25f = String(++i); out.push({ f: el.dataset.c25f }); }
    for (const el of document.querySelectorAll('#app .vp *')) { if (el.closest('.am-v11, [hidden]') || !vis(el) || !el.closest(SELS)) continue;
      for (const ps of ['::before', '::after']) { const cs = getComputedStyle(el, ps), c = cs.content; if (!c || c === 'none' || c === 'normal') continue;
        const shape = c === '""' && (cs.clipPath !== 'none' || (cs.maskImage || cs.webkitMaskImage || 'none') !== 'none'); const t = shape ? '' : /^"[^"]+"$/.test(c) ? c.slice(1, -1).trim() : ''; if (!shape && (!t || !SYMBOL.test(t) || SEP.test(t))) continue;
        if (!el.dataset.c25) el.dataset.c25 = String(++i); out.push({ i: el.dataset.c25, ps: ps.slice(2), text: t, shape }); } }
    return out; }
  const stateOf = el => { const s = []; if (el.disabled || el.matches('[aria-disabled="true"], .is-disabled, .is-disabled *')) s.push('disabled');
    for (const a of ['aria-pressed', 'aria-selected', 'aria-checked', 'aria-expanded', 'aria-current']) if (el.getAttribute(a) && el.getAttribute(a) !== 'false') s.push(a.slice(5));
    const inv = el.closest('.is-invalid'); if (inv) s.push('invalid'); for (const c of el.classList) if (STATE.test(c) && c !== 'is-invalid') s.push(c);
    return s.join('+') || 'rest'; };
  const measure = (ctl) => {
    // v3.2.5 (item 6, D87): on touch a text field's clear top and bottom borders are its hit area, cut to its cell, so they need not be
    // equal; the field is drawn in its padding box, and that box's middle is its centre line
    let cr = ctl.getBoundingClientRect(); { const c = getComputedStyle(ctl); if (ctl.matches('input.inp, .t-date-input') && c.borderTopColor === 'rgba(0, 0, 0, 0)') { const t = parseFloat(c.borderTopWidth) || 0, b = parseFloat(c.borderBottomWidth) || 0; cr = { left: cr.left, right: cr.right, width: cr.width, top: cr.top + t, bottom: cr.bottom - b, height: cr.height - t - b }; } }
    const yc = (cr.top + cr.bottom) / 2, items = [];
    // a field's value is not a text node: its line is centred in the field's content box by the browser
    const field = el => { const r = el.getBoundingClientRect(), cs = getComputedStyle(el), m = fm(cs), bt = parseFloat(cs.borderTopWidth), bb = parseFloat(cs.borderBottomWidth), pt = parseFloat(cs.paddingTop), pb = parseFloat(cs.paddingBottom);
      const ct = r.top + bt + pt, ch = r.height - bt - bb - pt - pb, lh = cs.lineHeight === 'normal' ? m.asc + m.desc : parseFloat(cs.lineHeight);
      // the browser's own box for the field's text line, when it was read (it may use a line height other than the field's)
      const F = FIELDS.get(el.dataset.c25f), lhF = F ? (F.lh === 'normal' ? m.asc + m.desc : parseFloat(F.lh)) : lh;
      const base = F ? F.top + ((F.bottom - F.top) - lhF) / 2 + Math.floor((lhF - m.asc - m.desc) / 2) + m.asc : ct + (ch - lh) / 2 + Math.floor((lh - m.asc - m.desc) / 2) + m.asc; frac.of++; if (Math.abs((base - vpTop) - Math.round(base - vpTop)) > 0.01) frac.n++;
      return { kind: 'text', what: 'value', y: base - m.cap / 2, x: r.left + parseFloat(cs.borderLeftWidth) + parseFloat(cs.paddingLeft), fs: parseFloat(cs.fontSize), base }; };
    const vpTop = ctl.closest('.vp').getBoundingClientRect().top;
    if (ctl.matches('input')) { items.push(field(ctl)); return { cr, yc, items }; }
    const w = document.createTreeWalker(ctl, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT, { acceptNode: n => n.nodeType === 1 && (n.matches(POP) || n.matches('.vh, .visually-hidden') || (n.parentElement?.closest('svg')) || !vis(n)) ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT });
    for (const el of [ctl, ...ctl.querySelectorAll('[data-c25]')]) for (const q of (el.dataset.c25 && PBY.get(el.dataset.c25)) || []) {
      if (q.shape) { items.push({ kind: 'shape', what: 'generated ' + q.ps, y: (q.top + q.bottom) / 2, x: q.left }); continue; }
      const cs = getComputedStyle(el, '::' + q.ps), m = fm(cs), lh = cs.lineHeight === 'normal' ? m.asc + m.desc : parseFloat(cs.lineHeight), ink = glyphInk(cs, q.text);
      if (Math.abs((q.bottom - q.top) - lh) > 0.6) model.push(`generated ${q.text}: box ${(q.bottom - q.top).toFixed(1)} high, line ${lh}`);
      const base = q.top + ((q.bottom - q.top) - lh) / 2 + Math.floor((lh - m.asc - m.desc) / 2) + m.asc;
      items.push({ kind: 'glyph', what: q.text + ' (generated)', y: base - (ink.up - ink.down) / 2, x: q.left, h: ink.up + ink.down, cap: m.cap }); }
    for (let n; (n = w.nextNode());) {
      if (n.nodeType === 3) { const t = n.nodeValue.trim(); if (!t) continue; const p = n.parentElement, cs = getComputedStyle(p); if (parseFloat(cs.fontSize) === 0 || cs.opacity === '0') continue;
        const r = document.createRange(); const i0 = n.nodeValue.indexOf(t); r.setStart(n, i0); r.setEnd(n, i0 + t.length); const rects = [...r.getClientRects()].filter(q => q.width > 0); if (!rects.length) continue;
        if (new Set(rects.map(q => Math.round(q.top))).size > 1) { items.push({ kind: 'wrap' }); continue; }
        const q = rects[0], m = fm(cs); if (Math.abs(q.height - (m.asc + m.desc)) > 0.01) model.push(`${m.key.slice(0, 40)}: line box ${q.height}, face ${m.asc}+${m.desc}`);
        const base = q.top + m.asc; frac.of++; if (Math.abs((base - vpTop) - Math.round(base - vpTop)) > 0.01) frac.n++;
        if (SYMBOL.test(t) && !SEP.test(t)) { const ink = glyphInk(cs, t); items.push({ kind: 'glyph', what: t, y: base - (ink.up - ink.down) / 2, x: q.left, h: ink.up + ink.down, cap: m.cap, base }); }
        else items.push({ kind: 'text', what: t.slice(0, 18), y: base - m.cap / 2, x: q.left, fs: parseFloat(cs.fontSize), base, par: p, lh: parseFloat(cs.lineHeight), ws: cs.whiteSpace });
      } else if (n.matches(TEXTFIELD)) { items.push(field(n));
      } else if (n.matches('i.sg')) { const q = n.getBoundingClientRect(); items.push({ kind: 'status glyph', what: [...n.classList].find(c => c.startsWith('g-')) || 'sg', y: (q.top + q.bottom) / 2, x: q.left, h: q.height, cap: fm(getComputedStyle(n)).cap });
      } else if (n.tagName.toLowerCase() === 'svg') { if (!n.querySelector('use') && !n.matches('.ic, .brand-ic')) continue; let b; try { b = n.getBBox(); } catch { b = null; } const m = n.getScreenCTM();
        if (b && m && b.width + b.height > 0) { const ys = [[b.x, b.y], [b.x + b.width, b.y], [b.x, b.y + b.height], [b.x + b.width, b.y + b.height]].map(([x, y]) => m.b * x + m.d * y + m.f), xs = [[b.x, b.y], [b.x + b.width, b.y + b.height]].map(([x, y]) => m.a * x + m.c * y + m.e);
          items.push({ kind: 'icon', what: n.querySelector('use')?.getAttribute('href') || [...n.classList].join('.'), y: (Math.min(...ys) + Math.max(...ys)) / 2, x: Math.min(...xs) }); }
      } else if (n.matches('.sw-track, .cbx input, .sw i, .live-dot')) { const q = n.getBoundingClientRect(); items.push({ kind: 'box', what: n.className || n.type, y: (q.top + q.bottom) / 2, x: q.left }); }
    }
    return { cr, yc, items };
  };
  if (opts.mode === 'pos') { const out = {}; for (const ctl of document.querySelectorAll(opts.scope)) { if (!vis(ctl) || ctl.closest('[hidden]')) continue; const k = ctl.dataset.c25k ||= String(Object.keys(out).length + 1) + ':' + ctl.className;
      out[k] = measure(ctl).items.filter(i => i.kind !== 'wrap').map(i => [i.kind + ' ' + i.what, +i.x.toFixed(2), +i.y.toFixed(2)]); } return out; }
  const seen = new Set(), pid = new WeakMap(); let pn = 0;
  for (const frame of document.querySelectorAll('#app [data-frame]')) {
    const fid = frame.dataset.frame;
    for (const vp of frame.querySelectorAll('.vp')) { const pointer = vp.hasAttribute('data-touch') ? 'touch' : 'mouse';
      for (const [name, sel] of COMPONENTS) for (const ctl of vp.querySelectorAll(sel)) {
        if (seen.has(ctl) || ctl.closest('.am-v11, [hidden]') || !vis(ctl)) continue; seen.add(ctl);
        const { cr, yc, items } = measure(ctl), state = stateOf(ctl), vpT = vp.getBoundingClientRect().top;
        const cs = getComputedStyle(ctl);
        const sig = name + ' ' + [...ctl.classList].filter(c => !STATE.test(c)).join('.') + (pointer === 'touch' && ctl.matches('.inp, .rng input, .t-date-input') && cs.borderTopColor === 'rgba(0, 0, 0, 0)' ? ' (clear hit border)' : '');   // v3.2.5
        const texts = items.filter(i => i.kind === 'text' && i.base != null);
        const real = items.filter(i => i.kind !== 'wrap' && !(i.kind === 'text' && i.base != null && texts.some(o => o !== i && Math.abs(o.base - i.base) < 0.02 && o.fs > i.fs)));
        // one row only: a control whose content wraps or stacks has no single centre line
        // v3.2: a run that wraps at an inline shape (a role mark inside "Agent in control · ⌕ Scout") has no text node that wraps,
        // yet it is two lines: two pieces of text with one parent that may wrap, whose baselines are whole line-heights apart
        const twoLines = texts.some(a => a.lh > 0 && a.ws !== 'nowrap' && a.ws !== 'pre' && texts.some(b => b !== a && b.par === a.par && Math.abs(a.base - b.base) > a.lh * 0.5 && Math.abs(Math.abs(a.base - b.base) / a.lh - Math.round(Math.abs(a.base - b.base) / a.lh)) < 0.04));
        const multi = twoLines || ctl.matches('.panel-totp') || items.some(i => i.kind === 'wrap') ||   /* v3.2.6.1: the site's TOTP button stacks its code over its countdown */
          (real.length > 1 && Math.max(...real.map(i => i.y)) - Math.min(...real.map(i => i.y)) > Math.max(8, cr.height * 0.4));
        const row = { fid, name, sig, pointer, state, h: +cr.height.toFixed(2), n: real.length, multi, box: (pointer === 'touch' && ctl.matches('.inp, .rng input, .t-date-input') && cs.borderTopColor === 'rgba(0, 0, 0, 0)' ? ['hit', 'hit', cs.paddingTop, cs.paddingBottom] : [cs.borderTopWidth, cs.borderBottomWidth, cs.paddingTop, cs.paddingBottom]).join(' ')   /* v3.2.5: a touch field's clear border is its hit area (sized per field by hitCells), not its box */, lead: real.some(i => i.kind === 'text') ? +(Math.min(...real.filter(i => i.kind === 'text').map(i => i.x)) - cr.left).toFixed(2) : null, cls: [...ctl.classList].join('.'), grp: pid.get(ctl.parentElement) || (pid.set(ctl.parentElement, ++pn), pn), max: 0, worst: '' };
        if (multi) { skipped[name] = (skipped[name] || 0) + 1; rows.push(row); continue; }
        // on a 1× screen a line and a box are drawn on whole pixels; both are rounded the way the browser rounds them
        const px = v => vpT + Math.round(v - vpT + 1e-7), ycPx = (px(cr.top) + px(cr.bottom)) / 2;
        for (const it of real) { const snap = it.base != null ? (px(it.base) - it.base) - (ycPx - yc) : 0, dg = it.y - yc, dp = dg + snap, d = Math.abs(dp) > Math.abs(dg) ? dp : dg; if (Math.abs(snap) > 0.01) row.snapped = true; if (Math.abs(d) > Math.abs(row.max)) { row.max = +d.toFixed(2); row.worst = `${it.kind} ${it.what}`; }
          if (Math.abs(d) > TOL + 1e-6) faults.push(`${fid}: ${name} (${[...ctl.classList].join('.') || ctl.tagName.toLowerCase()}) · ${state} · ${pointer} · ${it.kind} “${it.what}” is ${d > 0 ? '+' : ''}${d.toFixed(2)} px ${d > 0 ? 'low' : 'high'}${Math.abs(snap) > 0.01 && Math.abs(dp) > Math.abs(dg) ? ' on a 1× screen (its line sits on a part pixel)' : ''}`);
          if ((it.kind === 'status glyph') && (it.h / it.cap < 0.9 || it.h / it.cap > 1.1)) faults.push(`${fid}: ${name} · status glyph ${it.what} is ${(it.h / it.cap).toFixed(2)} of the cap height`);
        }
        rows.push(row);
      }
    }
  }
  // a state never changes the box: within one component, variant and pointer, the border and padding are the same in every state,
  // and where the content starts at the left edge (fields, selects, menus) it starts at the same place
  const LEFT = new Set(['date field', 'text field', 'select', 'select option', 'menu item']), groups = new Map();
  for (const r of rows) { const k = r.sig + ' · ' + r.pointer + ' · ' + r.h; (groups.get(k) || groups.set(k, []).get(k)).push(r); }
  for (const [k, g] of groups) { const boxes = new Set(g.map(r => r.box)); if (boxes.size > 1) faults.push(`${k}: the box changes with the state: ${[...boxes].join(' | ')} (${g.find(r => r.box !== g[0].box).fid} ${g.find(r => r.box !== g[0].box).state})`);
    if (LEFT.has(g[0].name)) for (const grp of new Set(g.map(r => r.grp))) { const sib = g.filter(r => r.grp === grp && r.lead != null), leads = new Set(sib.map(r => r.lead)); if (leads.size > 1) faults.push(`${sib[0].fid}: ${k}: the content of neighbours starts at ${[...leads].join(' and ')} px`); }
    // the same field in its states (rest, chosen, invalid, disabled, open): the value starts at the same place
    if (g[0].name === 'date field' || g[0].name === 'text field' || g[0].name === 'select') { const leads = new Set(g.filter(r => r.lead != null).map(r => r.lead)); if (leads.size > 1) faults.push(`${k}: the value starts at ${[...leads].join(' and ')} px in different states`); } }
  return { rows, faults, skipped, frac, model: [...new Set(model)].slice(0, 12), faces: [...mcache.values()].map(m => `${m.key.slice(0, 34)} asc ${m.asc} desc ${m.desc} cap ${m.cap.toFixed(2)}`) };
};

// C25/C26 calibration: the sweep's model against pixels. A strip of samples is drawn inside the kit frame (white on black),
// photographed at the device's own pixels, and each sample's ink rows are read back. Returns one row per sample.
async function calibrate(kp, kc, kroot, ksweep, shotPath = null) {
  // v3.2.3: the CLI seat-health mark (behind, ≠) is parked in #669 and gone from the sprite; every other shape is calibrated as before
  // v3.2.3 item 11: the unknown state's hollow ? is calibrated like the others
  const SH = ['ok', 'danger', 'warn', 'review', 'info', 'working', 'neutral', 'queued', 'loading', 'absent', 'unknown'];
  await kp.evaluate((SH) => { const vp = document.querySelector('[data-frame="K.1440"] .vp'); vp.scrollIntoView({ block: 'start' });
    const W = 'color:#fff !important;background:#000 !important;border-color:#000 !important;box-shadow:none !important;outline:0 !important';
    const cell = (label, html) => `<div class="c25cell" data-label="${label}" style="width:64px;height:64px;display:grid;place-items:center;background:#000;overflow:hidden">${html}</div>`;
    const out = [];
    for (const fs of [10, 11, 12, 13, 14, 16]) for (const w of [400, 700]) out.push(cell(`text ${fs}px ${w}`, `<span class="c25-cal" style="display:flex;align-items:center;height:32px;font:${w} ${fs}px/18px var(--mono);${W}">H</span>`));
    for (const [h, lh, fs] of [[33, 18, 12], [32, 17, 12], [24, 18, 11], [44, 18, 13], [28, 16, 12], [22, 18, 11]]) out.push(cell(`text ${fs}px in ${h}px, line ${lh}`, `<span class="c25-cal" style="display:flex;align-items:center;height:${h}px;font:400 ${fs}px/${lh}px var(--mono);${W}">H</span>`));
    out.push(cell('button', `<button type="button" class="btn c25-cal" style="${W}">H</button>`), cell('small button', `<button type="button" class="btn sm c25-cal" style="${W}">H</button>`), cell('tab', `<button type="button" class="sub-tab c25-cal" style="${W}">H</button>`));
    out.push(cell('field', `<input class="inp c25-cal" value="H" style="width:40px;${W}">`), cell('field 44px', `<input class="inp c25-cal" value="H" style="width:40px;min-height:44px;${W}">`), cell('field 16px type', `<input class="inp c25-cal" value="H" style="width:40px;min-height:44px;font-size:16px;${W}">`),
      cell('date field value', `<span class="t-date c25-host"><span class="t-date-box c25-cal" style="width:50px;${W}"><input class="t-date-input" value="H" style="${W}"></span></span>`),
      cell('date field value, touch', `<span class="t-date c25-host"><span class="t-date-box c25-cal" style="width:50px;height:44px;${W}"><input class="t-date-input" value="H" style="${W}"></span></span>`));
    for (const k of SH) for (const fs of [11, 12, 13, 14]) out.push(cell(`glyph ${k} ${fs}px`, `<span class="c25-cal" style="display:flex;align-items:center;height:32px;font:400 ${fs}px/18px var(--mono);${W}"><i class="sg g-${k}"></i></span>`));
    for (const k of ['ok', 'working']) out.push(cell(`glyph ${k} on a baseline, 12px`, `<span class="c25-cal" style="display:inline-block;font:400 12px/18px var(--mono);${W}"><i class="sg g-${k}"></i></span>`));
    out.push(cell('disclosure closed', `<details class="disc"><summary class="c25-cal" style="${W};--subtle:#fff"><span style="font-size:0">x</span></summary></details>`), cell('disclosure open', `<details class="disc" open><summary class="c25-cal" style="${W};--subtle:#fff"><span style="font-size:0">x</span></summary></details>`));
    out.push(cell('option tick', `<span class="t-sel-opt c25-cal" aria-selected="true" style="width:40px;${W}"></span>`), cell('checkbox tick', `<label class="cbx c25-cal" style="${W}"><input type="checkbox" checked style="color:#fff !important;background-color:#000 !important;border-color:#000 !important;box-shadow:none !important;outline:0 !important"></label>`));
    for (const n of ['usage', 'agents', 'layers', 'cal', 'close', 'send', 'check', 'arrow-left', 'arrow-up', 'arrow-down', 'arrow-right']) out.push(cell(`icon ${n}`, `<span class="c25-cal" style="display:flex;align-items:center;height:32px;${W}"><svg class="ic" viewBox="0 0 16 16"><use href="#ic-${n}"/></svg></span>`));
    const strip = document.createElement('div'); strip.id = 'c25cal'; strip.style.cssText = 'position:absolute;left:0;top:0;z-index:99999;background:#000;display:flex;flex-wrap:wrap;width:1280px'; strip.innerHTML = out.join(''); vp.append(strip); }, SH);
  await kp.waitForTimeout(150);
  const tags = await ksweep({ mode: 'tag' }), pseudo = [], fields = [];
for (const t of tags) { if (t.f) { const { nodeId } = await kc.send('DOM.querySelector', { nodeId: kroot.nodeId, selector: `[data-c25f="${t.f}"]` }); if (!nodeId) continue;
    try { const { node } = await kc.send('DOM.describeNode', { nodeId, depth: -1, pierce: true }); const ed = (node.shadowRoots?.[0]?.children || []).find(x => x.nodeName === 'DIV'); if (!ed) continue;
      const q = (await kc.send('DOM.getBoxModel', { backendNodeId: ed.backendNodeId })).model.content; const ids = (await kc.send('DOM.pushNodesByBackendIdsToFrontend', { backendNodeIds: [ed.backendNodeId] })).nodeIds;
      const lh = (await kc.send('CSS.getComputedStyleForNode', { nodeId: ids[0] })).computedStyle.find(x => x.name === 'line-height')?.value; fields.push({ i: t.f, top: Math.min(q[1], q[3]), bottom: Math.max(q[5], q[7]), lh }); } catch { /* not rendered */ } continue; }
    const { nodeId } = await kc.send('DOM.querySelector', { nodeId: kroot.nodeId, selector: `[data-c25="${t.i}"]` }); if (!nodeId) continue;
    const { node } = await kc.send('DOM.describeNode', { nodeId, depth: 0 }); const pe = (node.pseudoElements || []).find(x => x.pseudoType === t.ps); if (!pe) continue;
    try { const { model } = await kc.send('DOM.getBoxModel', { backendNodeId: pe.backendNodeId }); const q = model.content; pseudo.push({ ...t, left: Math.min(q[0], q[6]), top: Math.min(q[1], q[3]), bottom: Math.max(q[5], q[7]) }); } catch { /* not rendered */ } }
  const pos = await ksweep({ mode: 'pos', scope: '#c25cal .c25-cal', pseudo, fields });
  const cells = await kp.evaluate(() => { const s = document.getElementById('c25cal').getBoundingClientRect(); return [...document.querySelectorAll('#c25cal .c25cell')].map(c => { const r = c.getBoundingClientRect(), k = c.querySelector('.c25-cal'); return { label: c.dataset.label, x: r.left - s.left, y: r.top - s.top, top: r.top, key: k.dataset.c25k }; }); });
  const shotBuf = await kp.locator('#c25cal').screenshot(); if (shotPath) (await import('node:fs')).writeFileSync(shotPath, shotBuf);
  const shot = shotBuf.toString('base64');
  const ink = await kp.evaluate(async ({ shot, cells }) => { const i = new Image(); await new Promise(r => { i.onload = r; i.src = 'data:image/png;base64,' + shot; }); const c = new OffscreenCanvas(i.width, i.height), x = c.getContext('2d'); x.drawImage(i, 0, 0);
    const k = i.width / document.getElementById('c25cal').getBoundingClientRect().width;
    return cells.map(cl => { const d = x.getImageData(Math.round(cl.x * k), Math.round(cl.y * k), Math.round(64 * k), Math.round(64 * k)), w = d.width, h = d.height; let M = 0; const row = new Float32Array(h);
      for (let yy = 0; yy < h; yy++) for (let xx = 0; xx < w; xx++) { const v = d.data[(yy * w + xx) * 4 + 1]; if (v > row[yy]) row[yy] = v; if (v > M) M = v; }
      // ink edges to a fraction of a pixel: an edge row's coverage is its share of the full brightness
      let t = -1, b = -1; for (let yy = 0; yy < h; yy++) if (row[yy] >= M * 0.1) { if (t < 0) t = yy; b = yy; } if (t < 0) return null;
      const top = t + (1 - Math.min(1, row[t] / M)), bot = b + Math.min(1, row[b] / M); return { top: top / k, bottom: bot / k, rows: b - t + 1 }; }); }, { shot, cells });
  await kp.evaluate(() => document.getElementById('c25cal').remove());
  return cells.map((cl, i) => { const it = (pos[cl.key] || [])[0], px = ink[i]; return { label: cl.label, model: it ? +(it[2] - cl.top).toFixed(2) : null, pixels: px ? +((px.top + px.bottom) / 2).toFixed(2) : null, inkHeight: px ? +(px.bottom - px.top).toFixed(2) : null, rows: px?.rows }; });
}

const FORCED_SCOPE = '.vp :is(.btn, .ibtn, .brand-btn, .chip, .seg button, .sub-tab, .t-sel-btn, .t-sel-opt, .menu-item, .t-date-box, .t-date-day, .t-date-nav, input.inp, .sw, .cbx, .lat-strip, .disc > summary, .qh-ctl, .lrow, .thumb, .since-i, .doc-ta)';

// boxes the page cannot read itself: generated marks and the inner line of text fields
async function readBoxes(cdp, root, tags) {
  const pseudo = [], fields = [];
  for (const t of tags) {
    if (t.f) { const { nodeId } = await cdp.send('DOM.querySelector', { nodeId: root.nodeId, selector: `[data-c25f="${t.f}"]` }); if (!nodeId) continue;
      try { const { node } = await cdp.send('DOM.describeNode', { nodeId, depth: -1, pierce: true }); const ed = (node.shadowRoots?.[0]?.children || []).find(x => x.nodeName === 'DIV'); if (!ed) continue;
        const q = (await cdp.send('DOM.getBoxModel', { backendNodeId: ed.backendNodeId })).model.content; const ids = (await cdp.send('DOM.pushNodesByBackendIdsToFrontend', { backendNodeIds: [ed.backendNodeId] })).nodeIds;
        const lh = (await cdp.send('CSS.getComputedStyleForNode', { nodeId: ids[0] })).computedStyle.find(x => x.name === 'line-height')?.value; fields.push({ i: t.f, top: Math.min(q[1], q[3]), bottom: Math.max(q[5], q[7]), lh }); } catch { /* not rendered */ }
      continue; }
    const { nodeId } = await cdp.send('DOM.querySelector', { nodeId: root.nodeId, selector: `[data-c25="${t.i}"]` }); if (!nodeId) continue;
    const { node } = await cdp.send('DOM.describeNode', { nodeId, depth: 0 }); const pe = (node.pseudoElements || []).find(x => x.pseudoType === t.ps); if (!pe) continue;
    try { const { model } = await cdp.send('DOM.getBoxModel', { backendNodeId: pe.backendNodeId }); const q = model.content; pseudo.push({ ...t, left: Math.min(q[0], q[6]), top: Math.min(q[1], q[3]), bottom: Math.max(q[5], q[7]) }); } catch { /* not rendered */ }
  }
  return { pseudo, fields };
}

export async function alignmentCheck(browser, targetPath, { tol = 0.5, shotPath = null } = {}) {
  const url = pathToFileURL(resolve(targetPath)).href + '?still', faults = [];
  const open = async () => { const p = await browser.newPage({ viewport: { width: 1600, height: 1000 }, colorScheme: 'dark' }); await p.goto(url); await p.evaluate(() => document.fonts.ready); await p.waitForTimeout(400); await p.locator('[data-scale="act"]').click(); await p.waitForTimeout(300); return p; };
  // 1 · every control in every frame
  const page = await open(), sweep = o => page.evaluate(`(${SWEEP})(${JSON.stringify(o || {})})`);
  const cdp = await page.context().newCDPSession(page); await cdp.send('DOM.enable'); await cdp.send('CSS.enable');
  const { root } = await cdp.send('DOM.getDocument', { depth: 0 });
  const tags = await sweep({ mode: 'tag' }), { pseudo, fields } = await readBoxes(cdp, root, tags);
  const r = await sweep({ pseudo, fields, tol });
  faults.push(...r.faults);
  const wantPseudo = tags.filter(t => !t.f).length; if (pseudo.length < wantPseudo * 0.75) faults.push(`only ${pseudo.length} of ${wantPseudo} generated marks could be measured`);
  if (r.model.length) faults.push(...r.model.map(m => `model: ${m}`));
  await page.close();
  // 2 · the kit alone: the calibration strip, then hover, pressed and focus forced on every kit control
  const kp = await open();
  await kp.evaluate(() => { for (const f of document.querySelectorAll('#app [data-frame]')) if (!/^K\./.test(f.dataset.frame) && !f.querySelector('[data-frame^="K."]')) f.remove(); });
  const kc = await kp.context().newCDPSession(kp); await kc.send('DOM.enable'); await kc.send('CSS.enable'); const kroot = (await kc.send('DOM.getDocument', { depth: 0 })).root;
  const ksweep = o => kp.evaluate(`(${SWEEP})(${JSON.stringify(o || {})})`);
  const calibration = await calibrate(kp, kc, kroot, ksweep, shotPath);
  for (const c of calibration) {
    if (c.model == null || c.pixels == null) { faults.push(`calibration: “${c.label}” could not be measured`); continue; }
    if (Math.abs(c.pixels - c.model) > tol) faults.push(`calibration: “${c.label}” is drawn ${(c.pixels - c.model).toFixed(2)} px from where the sweep's model puts it`);
    // sizes and line heights the kit does not use are probes of the model only (they show where a half-pixel line would land)
    if (!/^text (10|16)px|, line 1[67]$/.test(c.label) && Math.abs(c.pixels - 32) > tol + 0.05) faults.push(`calibration: “${c.label}” is drawn ${(c.pixels - 32).toFixed(2)} px off the centre line of its 64 px cell`);
  }
  // C26 · D74: in real pixels, a glyph is as tall as the capitals of its own text, within 1 px, at every size it is used at.
  // (The idle dot is the one exception by design: a dot as tall as a capital would be a disc. It is centred on the capitals instead.)
  const glyphSizes = [], rowsOf = l => calibration.find(c => c.label === l)?.rows;
  for (const c of calibration) { const m = c.label.match(/^glyph (\w+) (\d+)px$/); if (!m) continue; const text = rowsOf(`text ${m[2]}px 400`);
    glyphSizes.push({ glyph: m[1], textPx: +m[2], glyphRows: c.rows, capitalRows: text, inkPx: c.inkHeight });
    if (m[1] !== 'neutral' && (text == null || Math.abs(c.rows - text) > 1)) faults.push(`C26 glyph ${m[1]} at ${m[2]} px is ${c.rows} px high beside capitals of ${text} px`); }
  const rest = await ksweep({ mode: 'pos', scope: FORCED_SCOPE }), moved = [];
  const { nodeIds } = await kc.send('DOM.querySelectorAll', { nodeId: kroot.nodeId, selector: FORCED_SCOPE });
  for (const st of [['hover'], ['hover', 'active'], ['focus', 'focus-visible', 'focus-within']]) {
    for (const nodeId of nodeIds) await kc.send('CSS.forcePseudoState', { nodeId, forcedPseudoClasses: st });
    const now = await ksweep({ mode: 'pos', scope: FORCED_SCOPE });
    for (const [k, items] of Object.entries(rest)) { const b = now[k]; if (!b || b.length !== items.length) { moved.push(`${k}: ${st.join('+')} changes what is shown`); continue; }
      items.forEach((it, i) => { const dx = b[i][1] - it[1], dy = b[i][2] - it[2]; if (Math.abs(dx) > 0.01 || Math.abs(dy) > 0.01) moved.push(`${k}: ${st.join('+')} moves ${it[0]} by ${dx.toFixed(2)}, ${dy.toFixed(2)} px`); }); }
  }
  faults.push(...moved.map(m => `forced state: ${m}`));
  await kp.close();
  // the numbers: one row per component and pointer
  const by = {};
  for (const x of r.rows) { const k = `${x.name} · ${x.pointer}`, o = by[k] ||= { component: x.name, pointer: x.pointer, controls: 0, states: new Set(), maxOffsetPx: 0, worst: '' };
    o.controls++; o.states.add(x.state); if (!x.multi && Math.abs(x.max) > Math.abs(o.maxOffsetPx)) { o.maxOffsetPx = x.max; o.worst = `${x.worst} · ${x.fid} · ${x.state}`; } }
  const table = Object.values(by).map(o => ({ ...o, states: [...o.states].sort().join(', ') })).sort((a, b) => a.component.localeCompare(b.component) || a.pointer.localeCompare(b.pointer));
  return { faults, table, calibration, glyphSizes, counts: { controls: r.rows.length, frames: new Set(r.rows.map(x => x.fid)).size, generatedMarks: `${pseudo.length} of ${wantPseudo}`, fieldLines: fields.length, forcedStateControls: Object.keys(rest).length, forcedStates: 3, moved: moved.length, skipped: r.skipped, faces: r.faces, tolerancePx: tol } };
}

// run alone
if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const require = createRequire(join(process.env.PLAYWRIGHT_SOURCE || process.cwd(), 'package.json'));
  const { chromium } = require(process.env.PLAYWRIGHT_CORE || 'playwright-core');
  const here = fileURLToPath(new URL('.', import.meta.url)), target = process.argv[2] || join(here, 'versions', 'v3.2.1.html');
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM || '/usr/bin/chromium' });
  const res = await alignmentCheck(browser, target); await browser.close();
  console.log(res.table.map(t => `${(t.component + ' · ' + t.pointer).padEnd(34)} ${String(t.controls).padStart(4)} controls  max ${String(t.maxOffsetPx).padStart(6)} px  ${t.worst}`).join('\n'));
  if (process.argv.includes('--cal')) console.log(res.calibration.map(c => `${c.label.padEnd(36)} model ${String(c.model).padStart(6)} pixels ${String(c.pixels).padStart(6)} ink ${c.inkHeight} (${c.rows} rows)`).join('\n'));
  console.log(JSON.stringify(res.counts, null, 1));
  if (res.faults.length) { console.log(`${res.faults.length} faults:\n${res.faults.slice(0, 80).join('\n')}`); process.exit(1); }
  console.log('alignment: no control is more than 0.5 px off its centre line');
}
