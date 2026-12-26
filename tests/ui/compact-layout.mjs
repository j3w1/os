import { readFileSync } from 'node:fs';

export function compactFrameProbe({ servedPage = false } = {}) {
  const source = readFileSync(new URL('./layout-check.mjs', import.meta.url), 'utf8');
  const start = 'const v3Check = async rootSel => page.evaluate(';
  const end = '}, { rootSel, VPH: Object.fromEntries(VIEWPORTS_V3) });';
  const a = source.indexOf(start), b = source.indexOf(end, a);
  if (a < 0 || b < 0) throw new Error('layout-check.mjs changed: cannot find v3Check');

  // V3 compares the painted box. The transparent vertical field borders belong to the hit cell.
  const legacyBox = 'const r = el.getBoundingClientRect(), c = clip(r, el, vp); return { el, r, c, layer: el.closest(OVERLAY) };';
  const v2TextStyle = "const cs = getComputedStyle(el);\n        if (cs.display !== 'inline' && !/auto|scroll/.test(o.x + o.y))";
  const sidewaysClip = "if (o.x !== 'visible' && el.scrollWidth - el.clientWidth > 1.5)";
  const textRangeClip = 'if (lostX <= 2 && lostY <= 5) continue;';
  const probe = source.slice(a + start.length, b + 1);
  if (!probe.includes(legacyBox) || !probe.includes(v2TextStyle)
      || !probe.includes(sidewaysClip) || !probe.includes(textRangeClip)
      || !probe.includes('if (hh < 43.5)') || !probe.includes('if (touch && a.r.height < 43.5)')) {
    throw new Error('layout-check.mjs changed: cannot adapt legacy touch geometry');
  }
  const compactProbe = probe
    .replace(legacyBox, `const box = el.getBoundingClientRect(), style = getComputedStyle(el);
        const field = touch && el.matches('.inp, .rng input, .t-date-input') && style.borderTopColor === 'rgba(0, 0, 0, 0)';
        const r = field ? { left: box.left, right: box.right, top: box.top + parseFloat(style.borderTopWidth),
          bottom: box.bottom - parseFloat(style.borderBottomWidth) } : box;
        const c = clip(r, el, vp);
        return { el, r, c, layer: el.closest(OVERLAY) };`)
    .replace('({ rootSel, VPH })', '({ rootSel, VPH, compact })')
    .replace(v2TextStyle, `const cs = getComputedStyle(el);
        const statusTip = el.textContent.trim();
        const hasFullEllipsisTip = el.matches('.utb-status > span, .mem-row .mn') && cs.textOverflow === 'ellipsis'
          && el.scrollWidth > el.clientWidth + 1 && statusTip && el.getAttribute('data-tip') === statusTip;
        if (cs.display !== 'inline' && !/auto|scroll/.test(o.x + o.y))`)
    .replace(sidewaysClip, "if (o.x !== 'visible' && el.scrollWidth - el.clientWidth > 1.5 && !hasFullEllipsisTip)")
    .replace(textRangeClip, 'if (lostY <= 5 && (lostX <= 2 || (hasFullEllipsisTip && tc.clipper === el))) continue;')
    .replace('if (hh < 43.5)', 'if (!compact && hh < 43.5)')
    .replace('if (touch && a.r.height < 43.5)', 'if (!compact && touch && a.r.height < 43.5)');
  if (!servedPage) return compactProbe;

  // The served shell includes a keyboard skip link and visually hidden live announcements.
  return compactProbe
    .replace("el.closest('.fold-line')", "el.closest('.fold-line, [data-page-skip]:not(:focus)')")
    .replace("st.closest('.utb, .sub-bar')", "st.closest('.utb, .sub-bar, .vh')");
}

// Compact layout rules from DESIGNER-SPEC-3.2.5 and DESIGNER-SPEC-3.2.6.
// The caller supplies the existing offline, guarded Playwright page.

export async function compactTouchLayout(page, { root = '#app .vp', controls } = {}) {
    return page.evaluate(({ root, controls }) => {
      const faults = [], n = { frames: 0, controls: 0 };
      const CTL = controls || 'a[href], button, summary, input:not([type="hidden"]), select, textarea, [role="button"], [role="tab"], [role="switch"], label.sw, label.cbx, .rng2-track, .am3-n, .t-date-box, .thumb, .lrow, .data-row, .since-i, .sub-tab, .utb';
      const drawn = el => { const r = el.getBoundingClientRect(), cs = getComputedStyle(el); if (el.matches('.inp, .rng input, .t-date-input') && cs.borderTopColor === 'rgba(0, 0, 0, 0)') { const bt = parseFloat(cs.borderTopWidth) || 0, bb = parseFloat(cs.borderBottomWidth) || 0; return { x: r.left, y: r.top + bt, w: r.width, h: r.height - bt - bb }; } return { x: r.left, y: r.top, w: r.width, h: r.height }; };
      for (const vp of document.querySelectorAll(root)) {
        if (!vp.hasAttribute('data-touch') || !vp.getClientRects().length) continue;
        const frame = vp.closest('[data-frame]')?.dataset.frame || location.pathname;
        n.frames++;
        const els = [...vp.querySelectorAll(CTL)].filter(e => e.getClientRects().length), z = vp.getBoundingClientRect().width / (vp.offsetWidth || 1) || 1;
        const t = els.map(drawn), vh0 = vp.offsetHeight, touch = vp.getAttribute('data-touch');
        vp.removeAttribute('data-touch');
        const m = els.map(drawn), vh1 = vp.offsetHeight;
        vp.setAttribute('data-touch', touch);
        n.controls += els.length;
        if (Math.abs(vh0 - vh1) > 0.5) faults.push(`${frame}: K2 the page is ${vh0} px high with touch and ${vh1} px with a mouse`);
        let shown = 0;
        els.forEach((e, i) => { const a = t[i], b = m[i]; const grow = a.w > b.w + 0.5 || a.h > b.h + 0.5, move = Math.abs(a.x - b.x) > 0.5 * z || Math.abs(a.y - b.y) > 0.5 * z;
          if ((grow || move) && shown++ < 6) faults.push(`${frame}: K2 <${e.tagName.toLowerCase()} .${[...e.classList].slice(0, 2).join('.')}> “${(e.getAttribute('aria-label') || e.textContent || '').trim().replace(/\s+/g, ' ').slice(0, 24)}” is ${(a.w / z).toFixed(1)} × ${(a.h / z).toFixed(1)} with touch, ${(b.w / z).toFixed(1)} × ${(b.h / z).toFixed(1)} with a mouse${move ? ', and moves' : ''}`); });
      }
      return { faults, n };
    }, { root, controls });
}

export async function compactDeckLayout(page, { css, engine, html, kitChecked }) {
  // target, the touch link tap area, I11's touch sizes) are marked where they stood. Item 3 changes C4.
  //   K1  touch hit cells: every control's hit area is at least 44 × 44, or (where it is short) each short side meets a neighbour's
  //       area, the page edge or the edge of a box that clips it; a packed run's item (calendar day, list row, option, menu item, file
  //       row) is its own cell; no two hit areas overlap anywhere (items in different layers, such as a popover, do not meet)
  //   K2  no touch growth: on every touch frame each control's drawn box is the box it has with the touch attribute off (same page,
  //       same width, a mouse), and nothing moves; the Agent Map lays out the same nodes for touch and for a mouse at every touch width
  //   R1  Releases' total is the 14-day series' total            R2  the Releases search field and its three states
  //   W4  Work's waiting panel is at most the timeline's height and equals it when its list scrolls; it follows a resize; Steps keeps 440
  //   T5  the timeline's hour labels stand at their times on the segments' scale
  //   S7  every selected-tab rule also matches a link tab (aria-current="page"), and draws it the same
  //   L8  the look note draws no role mark without a structured role   D9  Dashboard release rows: placement word in its tone, no git mark
  // ==========================================================================
    const f325 = [], v325 = {};
    const OVERLAY = '.menu, .t-sel-list, .t-date-cal, .ver-pop, .dlg, .drw, .am-sheet, .tip, .kbd-mock, .scrim, .inbox';
    // ---- K1 ----
    const k1 = await page.evaluate(OVERLAY => {
      const faults = [], n = { frames: 0, controls: 0, full: 0, packed: 0, met: 0, nodes: 0 };
      const CTL = 'a[href], button, summary, input:not([type="hidden"]), select, textarea, [role="button"], [role="tab"], [role="switch"], label.sw, label.cbx, .rng2-track';
      // packed runs: rows and days that fill their own cells, and options side by side in one control (each its own width)
      const PACKED = '.t-date-day, .lrow, .data-row, .ft-row, .t-sel-opt, .menu-item', ROW = '.split > .btn, .seg > button, .t-date-clear, .t-date-btn';
      const FIELD = '.inp, .rng input, .t-date-input';
      const name = el => `<${el.tagName.toLowerCase()}${el.classList.length ? ' .' + [...el.classList].slice(0, 2).join('.') : ''}> “${(el.getAttribute('aria-label') || el.textContent || el.value || '').trim().replace(/\s+/g, ' ').slice(0, 26)}”`;
      for (const vp of document.querySelectorAll('#app .vp[data-touch]')) {
        const fr = vp.closest('[data-frame]'); if (!fr || !vp.getClientRects().length) continue; const fid = fr.dataset.frame; n.frames++;
        const vr = vp.getBoundingClientRect(), z = vr.width / (vp.offsetWidth || vr.width) || 1;
        const L = r => ({ x1: (r.left - vr.left) / z, y1: (r.top - vr.top) / z, x2: (r.right - vr.left) / z, y2: (r.bottom - vr.top) / z });
        const els = [];
        for (const el of vp.querySelectorAll(CTL)) {
          if (!el.getClientRects().length || (el.checkVisibility && !el.checkVisibility({ checkVisibilityCSS: true }))) continue;
          if (el.closest('.kbd-mock, .br-page, [aria-hidden="true"], details:not([open]) > :not(summary)')) continue;
          if (el.matches('.rng2-track input')) continue;                                   // the track is the control (G3)
          if (el.matches('input, select, textarea') && el.closest('label') && !el.closest('label').matches('.rng2-track label')) continue;   // its label takes the tap
          if (el.matches('a') && getComputedStyle(el).display === 'inline') continue;      // a link inside a sentence
          if (el.closest('a[href], button') && el.closest('a[href], button') !== el) continue;   // a part of a control
          els.push(el);
        }
        const labels = [...vp.querySelectorAll('label:not(.sw):not(.cbx)')].filter(l => l.querySelector('input:not([type="hidden"]), select, textarea') && l.getClientRects().length && !l.closest('.kbd-mock, .br-page'));
        const items = [];
        const clipOf = (el, h) => { const cut = { t: false, r: false, b: false, l: false, scroll: false }; let q = el.parentElement;
          for (; q && q !== vp.parentElement; q = q.parentElement) { const cs = getComputedStyle(q); if (q === vp || cs.overflowX !== 'visible' || cs.overflowY !== 'visible' || cs.clipPath !== 'none' || cs.contain.includes('paint')) {
            const c = L(q.getBoundingClientRect()), sc = q !== vp && /auto|scroll/.test(cs.overflowX + cs.overflowY), h0 = { ...h };
            if (h.y1 < c.y1 - 0.25) { h.y1 = c.y1; cut.t = true; } if (h.y2 > c.y2 + 0.25) { h.y2 = c.y2; cut.b = true; } if (h.x1 < c.x1 - 0.25) { h.x1 = c.x1; cut.l = true; } if (h.x2 > c.x2 + 0.25) { h.x2 = c.x2; cut.r = true; }
            if (sc && (h.y1 !== h0.y1 || h.y2 !== h0.y2 || h.x1 !== h0.x1 || h.x2 !== h0.x2)) cut.scroll = true;
            if (Math.abs(h.y1 - c.y1) < 0.6) cut.t = true; if (Math.abs(h.y2 - c.y2) < 0.6) cut.b = true; if (Math.abs(h.x1 - c.x1) < 0.6) cut.l = true; if (Math.abs(h.x2 - c.x2) < 0.6) cut.r = true; } }
          return cut; };
        for (const el of [...els, ...labels]) {
          const r = L(el.getBoundingClientRect()), cs = getComputedStyle(el); let hit = { ...r }, packed = el.matches(PACKED), kind = 'own';
          if (el.matches('.am3-n')) { const hh = el.querySelector(':scope > .am3-hit'); if (hh && hh.getClientRects().length) { hit = L(hh.getBoundingClientRect()); kind = 'node'; } n.nodes++; }
          else if (!packed && !el.matches(FIELD) && el.tagName !== 'LABEL' || el.matches('label.sw, label.cbx, .rng2-track')) {
            const a = getComputedStyle(el, '::after');
            if (a.content !== 'none' && a.position === 'absolute' && a.display !== 'none') { const bl = parseFloat(cs.borderLeftWidth) || 0, bt = parseFloat(cs.borderTopWidth) || 0, br = parseFloat(cs.borderRightWidth) || 0, bb = parseFloat(cs.borderBottomWidth) || 0;
              const pad = { x1: r.x1 + bl, y1: r.y1 + bt, x2: r.x2 - br, y2: r.y2 - bb }, top = parseFloat(a.top), left = parseFloat(a.left), w = parseFloat(a.width), h = parseFloat(a.height);
              if ([top, left, w, h].every(Number.isFinite)) { const tr = new DOMMatrixReadOnly(a.transform === 'none' ? undefined : a.transform); hit = { x1: pad.x1 + left + tr.m41, y1: pad.y1 + top + tr.m42, x2: pad.x1 + left + tr.m41 + w, y2: pad.y1 + top + tr.m42 + h }; kind = 'after'; } } }
          hit = { x1: Math.min(hit.x1, r.x1), y1: Math.min(hit.y1, r.y1), x2: Math.max(hit.x2, r.x2), y2: Math.max(hit.y2, r.y2) };
          if (el.tagName === 'LABEL') for (const f of el.querySelectorAll('input:not([type="hidden"]), select, textarea')) { if (!f.getClientRects().length) continue; const q = L(f.getBoundingClientRect()); hit = { x1: Math.min(hit.x1, q.x1), y1: Math.min(hit.y1, q.y1), x2: Math.max(hit.x2, q.x2), y2: Math.max(hit.y2, q.y2) }; }
          // a control the frame shows part-scrolled out of a list is reached by scrolling it in; its sliver is not its area
          let sc = false; { for (let q = el.parentElement; q && q !== vp; q = q.parentElement) { const c = getComputedStyle(q); if (/auto|scroll/.test(c.overflowX + c.overflowY)) { const k = L(q.getBoundingClientRect()); if (r.y1 < k.y1 - 0.5 || r.y2 > k.y2 + 0.5 || r.x1 < k.x1 - 0.5 || r.x2 > k.x2 + 0.5) { sc = true; break; } } } } if (sc) n.scrolled = (n.scrolled || 0) + 1;
          const whole = { ...hit }, cut = clipOf(el, hit);
          if (hit.x2 - hit.x1 < 0.5 || hit.y2 - hit.y1 < 0.5) continue;   // scrolled out of its box: no finger reaches it there
          items.push({ el, r, hit, whole, cut, packed, kind, layer: el.closest(OVERLAY), scrolled: sc });   // part-scrolled: still a neighbour, not judged
        }
        n.controls += items.length;
        const ov = (a, b) => Math.min(a.x2, b.x2) - Math.max(a.x1, b.x1) > 0.5 && Math.min(a.y2, b.y2) - Math.max(a.y1, b.y1) > 0.5;
        for (let i = 0; i < items.length; i++) for (let j = i + 1; j < items.length; j++) {
          const a = items[i], b = items[j]; if (a.layer !== b.layer || a.el.contains(b.el) || b.el.contains(a.el) || !ov(a.hit, b.hit)) continue;
          if (ov(a.r, b.r)) continue;   // drawn boxes that overlap are V3's fault, not a hit-area one
          faults.push(`${fid}: K1 the hit areas of ${name(a.el)} and ${name(b.el)} overlap by ${(Math.min(a.hit.x2, b.hit.x2) - Math.max(a.hit.x1, b.hit.x1)).toFixed(1)} × ${(Math.min(a.hit.y2, b.hit.y2) - Math.max(a.hit.y1, b.hit.y1)).toFixed(1)} px`);
        }
        for (const it of items) {
          if (it.packed) { n.packed++; continue; }
          if (it.scrolled) continue;
          const row = it.el.matches(ROW), S = it.cut.scroll ? it.whole : it.hit, w = S.x2 - S.x1, h = S.y2 - S.y1; if ((row || w >= 43.5) && h >= 43.5) { n.full++; continue; }
          // a short side has to meet something: another control's area, the page edge, or the edge of a box that clips it
          const meets = side => { if (it.cut[side]) return true; const H = it.hit;
            const at = (d) => d > -0.75 && d < 2.01;   // d: how far the neighbour's area reaches past the side (a shared border: 2 px at most)
            return items.some(o => o !== it && o.layer === it.layer && !o.el.contains(it.el) && !it.el.contains(o.el) && (side === 't' ? at(o.hit.y2 - H.y1) && o.hit.y1 < H.y1 && Math.min(o.hit.x2, H.x2) - Math.max(o.hit.x1, H.x1) > 0.5
              : side === 'b' ? at(H.y2 - o.hit.y1) && o.hit.y2 > H.y2 && Math.min(o.hit.x2, H.x2) - Math.max(o.hit.x1, H.x1) > 0.5
              : side === 'l' ? at(o.hit.x2 - H.x1) && o.hit.x1 < H.x1 && Math.min(o.hit.y2, H.y2) - Math.max(o.hit.y1, H.y1) > 0.5
              : at(H.x2 - o.hit.x1) && o.hit.x2 > H.x2 && Math.min(o.hit.y2, H.y2) - Math.max(o.hit.y1, H.y1) > 0.5)); };
          const short = [...(h < 43.5 ? ['t', 'b'] : []), ...(w < 43.5 && !row ? ['l', 'r'] : [])].filter(s => !meets(s));
          if (short.length) faults.push(`${fid}: K1 ${name(it.el)} takes the tap over ${w.toFixed(1)} × ${h.toFixed(1)} px and its ${short.map(s => ({ t: 'top', b: 'bottom', l: 'left', r: 'right' })[s]).join(', ')} side meets nothing`);
          else n.met++;
        }
      }
      return { faults, n };
    }, OVERLAY);
    f325.push(...k1.faults); v325.k1 = k1.n;
    if (k1.n.frames < 60 || k1.n.controls < 1000) f325.push(`K1 measured only ${k1.n.frames} touch frames and ${k1.n.controls} controls`);
    const k2 = await compactTouchLayout(page);
    f325.push(...k2.faults); v325.k2 = k2.n;
    const k2map = await page.evaluate(() => { const faults = [], seen = [];
      for (const [W, H] of [[390, 844], [411, 793], [750, 665], [768, 1024]]) for (const k of [6, 17, 40, 60, 80]) {
        const a = window.devRenovation.parity(W, H, k, undefined, true), b = window.devRenovation.parity(W, H, k, undefined, false); seen.push(`${W}.${k}`);
        if (a.layout !== b.layout || a.detail !== b.detail || JSON.stringify(a.boxes) !== JSON.stringify(b.boxes)) faults.push(`K2 the Agent Map at ${W} × ${H} with ${k} agents lays out differently for touch (${a.layout} d${a.detail}) and a mouse (${b.layout} d${b.detail})`); }
      return { faults, maps: seen.length }; });
    f325.push(...k2map.faults); v325.k2.maps = k2map.maps;
    // ---- R1, R2, W4, T5, S7, L8, D9 ----
    const rest = await page.evaluate(async () => {
      const faults = [], n = {}, FX = window.devRenovation.fixtures(), F = id => document.querySelector(`[data-frame="${id}"]`), all = (s, r = document) => [...r.querySelectorAll(s)];
      const total = FX.dashboard.shipped14.reduce((a, d) => a + d[2] + d[3], 0);
      const relFrames = all('[data-frame^="V."][data-frame$=".releases"], [data-frame^="6."]');
      // R1
      n.r1 = 0; for (const f of relFrames) { const hd = all('.panel-hd', f).find(h => /Releases per day/.test(h.textContent)); if (!hd) continue; n.r1++; const t = hd.querySelector('.hd-r').textContent.trim(); if (t !== `${total} total`) faults.push(`${f.dataset.frame}: R1 Releases per day reads “${t}”, not “${total} total”`); }
      if (n.r1 < 10) faults.push(`R1 only ${n.r1} Releases frames found`);
      // R2
      const rows = FX.releases.rows, match = (r, q) => q.toLowerCase().split(/\s+/).filter(Boolean).every(w => `${r.v} ${r.issue} ${r.title}`.toLowerCase().includes(w));
      n.r2 = 0; for (const f of relFrames) { const sec = all('section.panel', f).find(s => /What shipped/.test(s.querySelector('.panel-hd')?.textContent || '')); if (!sec) continue; n.r2++;
        const qs = all('input[data-rel-search]', f), fid = f.dataset.frame; if (qs.length !== 1) { faults.push(`${fid}: R2 ${qs.length} search fields`); continue; }
        const q = qs[0], hdr = sec.querySelector('.panel-hd .hd-r'), sel = hdr.querySelector('[data-t-select]'), date = hdr.querySelector('[data-t-date]');
        if (!hdr.contains(q) || !sel || q.nextElementSibling !== sel) faults.push(`${fid}: R2 the search field is not beside the project filter in What shipped`);
        if (q.type !== 'search' || !q.classList.contains('inp') || !q.getAttribute('aria-label')) faults.push(`${fid}: R2 the search field is not a named kit text field`);
        if (date) { const a = q.getBoundingClientRect(), b = date.querySelector('.t-date-box').getBoundingClientRect(), cs = getComputedStyle(q), bt = cs.borderTopColor === 'rgba(0, 0, 0, 0)' ? parseFloat(cs.borderTopWidth) + parseFloat(cs.borderBottomWidth) : 0;
          if (Math.abs(a.height - bt - b.height) > 0.5 || Math.abs(a.width - b.width) > 0.5) faults.push(`${fid}: R2 the search field is ${a.width.toFixed(1)} × ${(a.height - bt).toFixed(1)}, the date field ${b.width.toFixed(1)} × ${b.height.toFixed(1)}`); }
        const shown = all('[data-rel-list] > .data-row', sec).map(r => r.getAttribute('href').split('/').pop()), want = rows.filter(r => match(r, q.value)).map(r => r.v);
        if (JSON.stringify(shown) !== JSON.stringify(want)) faults.push(`${fid}: R2 typed “${q.value}” shows ${shown.join(', ') || 'nothing'}, not ${want.join(', ') || 'nothing'}`);
        if (!want.length && !sec.querySelector('[data-rel-list] > .empty.inline[data-rel-none]')) faults.push(`${fid}: R2 no match but no empty row`); }
      for (const [id, q, k] of [['6.Q-1440', 'waiting', 1], ['6.Q-411', 'waiting', 1], ['6.Q0-1440', 'no-match', 0], ['6.Q0-411', 'no-match', 0], ['6.QX-1440', '', rows.length], ['6.QX-411', '', rows.length]]) { const f = F(id); if (!f) { faults.push(`R2 frame ${id} is missing`); continue; }
        const v = f.querySelector('input[data-rel-search]')?.value; if (v !== q) faults.push(`${id}: R2 the field holds “${v}”, not “${q}”`); if (all('[data-rel-list] > .data-row', f).length !== k) faults.push(`${id}: R2 ${all('[data-rel-list] > .data-row', f).length} rows, not ${k}`); }
      { const f = F('6.2'), q = f?.querySelector('input[data-rel-search]'); if (q) { const cnt = () => all('[data-rel-list] > .data-row', f).length, set = v => { q.value = v; q.dispatchEvent(new Event('input', { bubbles: true })); };
        set('no-match'); const a = cnt(), none = !!f.querySelector('[data-rel-none]'); set('legend'); const b = cnt(); set('#755'); const c = cnt(); set(''); const d = cnt();
        if (a !== 0 || !none || b !== 1 || c !== 1 || d !== rows.length) faults.push(`6.2: R2 typing filters ${a}/${b}/${c}/${d} rows (no-match, legend, #755, cleared), not 0/1/1/${rows.length}`); n.r2live = [a, b, c, d]; } }
      // W4
      n.w4 = 0; for (const reg of all('#app [data-wait-cap]')) { const vp = reg.closest('.vp'), tl = vp?.querySelector('[data-tl-panel]'), panel = reg.closest('.wait-panel'), fid = reg.closest('[data-frame]')?.dataset.frame; if (!tl || !panel || !reg.getClientRects().length) continue; n.w4++;
        const ph = panel.offsetHeight, th = tl.offsetHeight, scrolls = reg.scrollHeight > reg.clientHeight + 1;
        if (ph > th + 1) faults.push(`${fid}: W4 the waiting panel is ${ph} px, the timeline ${th} px`);
        if (scrolls && Math.abs(ph - th) > 1) faults.push(`${fid}: W4 the waiting list scrolls but the panel is ${ph} px, not the timeline's ${th} px`);
        if (/440px/.test(reg.getAttribute('style') || '') && !reg.style.maxHeight) faults.push(`${fid}: W4 a fixed 440 px cap on Work`); }
      if (n.w4 < 12) faults.push(`W4 only ${n.w4} capped Work regions found`);
      for (const reg of all('#app [data-frame*="steps"] .wait-scroll[data-land-scroll], #app [data-frame^="T.card"] .wait-scroll[data-land-scroll]')) if (reg.style.maxHeight !== '440px') faults.push(`${reg.closest('[data-frame]').dataset.frame}: W4 Steps' cap is ${reg.style.maxHeight}, not 440px`);
      { const f = F('2.1'), vp = f.querySelector('.vp'), reg = f.querySelector('[data-wait-cap]'), tl = f.querySelector('[data-tl-panel]'), w0 = vp.style.width; vp.style.width = '1100px';
        await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))); await new Promise(r => setTimeout(r, 60));
        const ph = reg.closest('.wait-panel').offsetHeight, th = tl.offsetHeight; vp.style.width = w0; await new Promise(r => setTimeout(r, 60));
        if (reg.scrollHeight > reg.clientHeight + 1 && Math.abs(ph - th) > 1) faults.push(`2.1: W4 after a resize to 1100 px the waiting panel is ${ph} px, the timeline ${th} px`); n.w4resize = [ph, th]; }
      // T5
      const mins = t => { const [h, m] = t.split(':').map(Number); return h * 60 + m; }, ax = FX.dashboard.timelineAxis; n.t5 = 0;
      for (const tl of all('#app [data-tl-panel]')) { if (!tl.getClientRects().length) continue; const track = tl.querySelector('.tl-track'), fid = tl.closest('[data-frame]')?.dataset.frame; if (!track) continue; n.t5++;
        const T = track.getBoundingClientRect(), z = T.width / track.offsetWidth || 1;
        for (const tk of all('.tl-axis .tk', tl)) { const r = tk.getBoundingClientRect(), now = tk.classList.contains('now'), first = tk.classList.contains('tk-0'), at = now ? 1 : (mins(tk.textContent.trim()) - mins(ax.from)) / (mins(ax.now) - mins(ax.from)), x = T.left + at * T.width, got = now ? r.right : first ? r.left : (r.left + r.right) / 2;
          if (Math.abs(got - x) > 1 * z) faults.push(`${fid}: T5 “${tk.textContent.trim()}” stands ${((got - x) / z).toFixed(1)} px off its time on the track`); }
        if (!tl.querySelector('.tl-axis .tk.now')) faults.push(`${fid}: T5 no now label`); }
      if (n.t5 < 9) faults.push(`T5 only ${n.t5} timelines found`);
      // S7: a link tab with aria-current="page" is drawn as the selected tab
      n.s7 = 0; for (const t of all('#app .sub-tab[aria-selected="true"]').slice(0, 40)) { if (!t.getClientRects().length) continue; const c = t.cloneNode(true); c.removeAttribute('aria-selected'); c.removeAttribute('role'); c.setAttribute('aria-current', 'page'); t.after(c);
        const a = getComputedStyle(t), b = getComputedStyle(c), keys = ['color', 'fontWeight', 'boxShadow', 'paddingLeft', 'gap']; const bad = keys.filter(k => a[k] !== b[k]);
        const tw = t.querySelector('.tw'), cw = c.querySelector('.tw'); if (tw && cw && getComputedStyle(tw).display !== getComputedStyle(cw).display) bad.push('tab word');
        if (bad.length) faults.push(`${t.closest('[data-frame]').dataset.frame}: S7 a link tab with aria-current="page" differs from the selected tab in ${bad.join(', ')}`); c.remove(); n.s7++; }
      // L8
      n.l8 = 0; for (const ln of all('#app .look-note')) { n.l8++; if (!FX.dashboard.lookNote.by && (ln.querySelector('.rm') || /[◎★⚒⌕◇✎▤▦]/.test(ln.textContent))) faults.push(`${ln.closest('[data-frame]').dataset.frame}: L8 the look note draws a role mark without a structured role`); }
      if (FX.dashboard.lookNote.by) faults.push('L8 the sample look note has a structured role; the board carries none');
      // D9
      for (const w of FX.dashboard.releases.map(r => r.where)) if (Object.keys(w).sort().join() !== 'tone,word' || !({ 'dev now': 'ok', 'edge now': 'info', earlier: 'neutral' })[w.word] || ({ 'dev now': 'ok', 'edge now': 'info', earlier: 'neutral' })[w.word] !== w.tone) faults.push(`D9 a Dashboard release is ${JSON.stringify(w)}`);
      n.d9 = 0; for (const card of all('#app section.panel[aria-label="Releases"]')) for (const row of all('.data-row', card)) { n.d9++; const fid = row.closest('[data-frame]').dataset.frame;
        if (row.querySelector('.git, [class*="git-"], .gsym, svg use[href*="merge"], svg use[href*="delivered"], svg use[href*="closed"]')) faults.push(`${fid}: D9 a Dashboard release row draws a git mark`);
        if (/dev earlier/.test(row.textContent)) faults.push(`${fid}: D9 a Dashboard release row says “dev earlier”`); }
      if (n.d9 < 20) faults.push(`D9 only ${n.d9} Dashboard release rows found`);
      return { faults, n };
    });
    f325.push(...rest.faults); Object.assign(v325, rest.n);
    // M10 (item 10, #788): a redraw keeps a packet whose route survives (it lands once, its pill kept); a receiver removed mid-flight
    // ends the packet with no pill.
    { const m = await page.evaluate(() => window.devRenovation.motionProof()), [a, b] = m; v325.m10 = m;
      if (!a || a.flyingAfterRedraw !== 1 || !a.sameElement || a.timeAfter < a.timeBefore || a.landed.length !== 1 || a.landed[0] !== 'wk-750b' || a.pills !== 1 || a.pillsAfterAnotherRedraw !== 1 || a.flying !== 0) f325.push(`M10 a packet across a state-change redraw: ${JSON.stringify(a)}`);
      if (!b || b.flyingAfterRedraw !== 0 || b.landed.length || b.pills || b.flying) f325.push(`M10 a packet whose receiver is removed: ${JSON.stringify(b)}`);
      const eng = engine;
      if (!/keepMotion\(\)/.test(eng) || /this\.sig\.replaceChildren\(\); for \(const p of this\.root\.querySelectorAll\('\.am3-pill'\)\) p\.remove\(\);\n/.test(eng.slice(eng.indexOf('layout(first'), eng.indexOf('trip(f, t)')))) f325.push('M10 layout() still clears every packet and pill'); }
    // S7, in the sheet: no selected-tab rule matches only aria-selected
    { const bad = (css.match(/[^{}]*\.sub-tab(?::not\()?\[aria-selected="true"\][^{}]*\{/g) || []).filter(r => !/aria-current="page"/.test(r)); if (bad.length) f325.push(`S7 ${bad.length} tab rules match aria-selected only: ${bad.map(b => b.trim().slice(0, 80)).join(' | ')}`); v325.s7rules = (css.match(/\.sub-tab:is\(\[aria-selected="true"\], \[aria-current="page"\]\)|\.sub-tab:not\(\[aria-selected="true"\], \[aria-current="page"\]\)/g) || []).length; }
    // the deck shows each kit part once: no K.411, no K.32.*
    { const ks = await page.evaluate(() => [...document.querySelectorAll('#app [data-frame^="K."]')].map(f => f.dataset.frame).filter(id => !id.startsWith('K.chk.'))); if (ks.some(k => k === 'K.411' || k.startsWith('K.32.'))) f325.push(`item 6: the deck still has ${ks.filter(k => k === 'K.411' || k.startsWith('K.32.')).join(', ')}`); v325.kitFrames = ks; v325.kitCheckFrames = kitChecked; }
    // ---- items 11–15 ----
    { const r = await page.evaluate(() => {
        const out = [], F = id => document.querySelector(`#app [data-frame="${id}"] .vp`), txt = el => (el ? el.textContent : '').replace(/\s+/g, ' ').trim();
        // P11 (item 11): Sign-ins is the waits alone, with production's note, and no gate; Vault has the summary, the account detail, and the gate
        const pw = [...document.querySelectorAll('#app .vp')].filter(vp => vp.querySelector('.pw-waits'));
        if (!pw.length) out.push('P11 no Passwords page frames found');
        for (const vp of pw) { const fid = vp.closest('[data-frame]').dataset.frame;
          if (vp.querySelector('[data-check-pair="passwords"], [data-gate]') || /Remove an entry|Remove account/.test(txt(vp))) out.push(`P11 ${fid}: Sign-ins still draws the gate`);
          if (!vp.querySelector('.pw-waits') || !/An agent's sign-in is paused on you/.test(txt(vp))) out.push(`P11 ${fid}: Sign-ins lacks the waits panel or its note`); }
        for (const id of ['13.V-411', '13.V-1440', '13.G-411', '13.G-750', '13.G-1440']) { const vp = F(id); if (!vp) { out.push(`P11 frame ${id} is missing`); continue; }
          if (txt(vp.querySelector('[data-vault-summary]')) !== '19 vault items · 6 folders · sync to Infisical on for 12') out.push(`P11 ${id}: the Vault summary reads “${txt(vp.querySelector('[data-vault-summary]'))}”`);
          if (!vp.querySelector('[data-vault-detail]')) out.push(`P11 ${id}: no account detail`);
          const open = id.startsWith('13.G'); if (open !== /Type the folder github\.com\/j3w1 to confirm/.test(txt(vp))) out.push(`P11 ${id}: the typed-word gate is ${open ? 'closed' : 'open'}`);
          if (!open && !/Remove account…/.test(txt(vp))) out.push(`P11 ${id}: no “Remove account…”`); }
        // B12 (item 12): the Browser has no row under the control bar and no placeholder pixels on its surface
        for (const f of document.querySelectorAll('#app [data-frame]')) { const vp = f.querySelector('.vp'); if (!vp || !vp.querySelector('.br-canvas')) continue;
          const d49 = f.dataset.frame.startsWith('1.D49-'), before = f.hasAttribute('data-d49-before');   // D49 before: the old live page, kept as a record
          const row = vp.querySelector('.sub-bar') || /1920 × 1080|Scout at work|Take control/.test(txt(vp.querySelector('.page') || vp).replace(txt(vp.querySelector('.utb, .topbar')), ''));
          if (vp.querySelector('.br-page, .br-agent') || (row && !before)) out.push(`B12 ${f.dataset.frame}: the Browser still draws the row under the control bar or a placeholder`);
          const cv = vp.querySelector('.br-canvas'); for (const k of cv.children) if (!k.matches('.scrim, .dlg, .br-drawer, .drw') && !(d49 && k.matches('.empty'))) out.push(`B12 ${f.dataset.frame}: the viewer surface draws <${k.tagName.toLowerCase()} class="${k.className}">`); }
        // U13 (item 13): the API-price and By project panels, from the fixture; every absent state; no Antigravity
        for (const id of ['8.1', '8.2']) { const vp = F(id); if (!vp) { out.push(`U13 frame ${id} is missing`); continue; }
          const api = vp.querySelector('[data-api-value]'), pj = vp.querySelector('[data-by-project]'); if (!api || !pj) { out.push(`U13 ${id}: a panel is missing`); continue; }
          if (!/\$764\s*this week/.test(txt(api)) || !/\$549\s*measured/.test(txt(api)) || !/about \$215\s*estimate/.test(txt(api)) || !/list prices as of Dec 1/.test(txt(api))) out.push(`U13 ${id}: the API panel reads “${txt(api).slice(0, 160)}”`);
          if (api.querySelectorAll('.api-wt-i').length !== 4) out.push(`U13 ${id}: ${api.querySelectorAll('.api-wt-i').length} task worktrees (4)`);
          if (pj.querySelectorAll('.pj-row:not(.pj-h)').length !== 8 || pj.querySelectorAll('.pj-b').length !== 16) out.push(`U13 ${id}: By project draws ${pj.querySelectorAll('.pj-row:not(.pj-h)').length} rows`);
          if (txt(pj.querySelector('[data-idle-projects]')) !== 'example.com · demo-shop · no tokens this week') out.push(`U13 ${id}: the idle line reads “${txt(pj.querySelector('[data-idle-projects]'))}”`);
          if (/antigravity/i.test(txt(api) + txt(pj)) || api.querySelector('[data-identity="antigravity"]') || pj.querySelector('[data-identity="antigravity"]')) out.push(`U13 ${id}: Antigravity is in a panel`);
          for (const b of pj.querySelectorAll('.pj-b')) { const w = parseFloat(b.querySelector('.pj-t i').style.width), t = parseFloat(b.querySelector('.pj-p').textContent); if (w !== t) out.push(`U13 ${id}: a share bar is ${w}% wide but reads ${t}%`); } }
        for (const id of ['8.A-1440', '8.A-411']) { const vp = F(id); if (!vp) { out.push(`U13 frame ${id} is missing`); continue; } const t = txt(vp.querySelector('[data-api-value]'));
          if (!/not measured/.test(t) || !/no list price/.test(t) || !/1\.84 M tokens left out/.test(t) || !vp.querySelector('[data-by-project-empty]') || vp.querySelector('[data-top-worktrees]')) out.push(`U13 ${id}: the absent states read “${t.slice(0, 200)}”`); }
        // R14 (item 14): Routes skipped, as production words it, only for a seat with a Pod launch record and a route dispatch
        const rows = [...document.querySelectorAll('#app [data-am-drawer]')].map(d => ({ d, who: txt(d.querySelector('.drw-hd h3')).replace(/^[^A-Za-z0-9#]+/, ''), r: d.querySelector('[data-route-skips]') }));
        const pod = rows.filter(x => x.who === 'pod' && x.r), b750 = rows.filter(x => x.who === 'Top bar CSS' && x.r);
        if (!pod.length) out.push('R14 no open drawer shows the pod Lead\'s Routes skipped');
        for (const x of pod) { const lines = [...x.r.children].map(txt); if (lines.join(' | ') !== 'codex · gpt-6.2-sol · high · Same model family as the author | agy-claude · claude-sonnet-5-5 · med · Route soft-drained') out.push(`R14 the pod Lead's skips read “${lines.join(' | ')}”`); }
        if (!b750.length || b750.some(x => txt(x.r) !== 'None')) out.push(`R14 the #750 builder's Routes skipped is not “None”`);
        for (const x of rows) if (x.r && !['pod', 'Top bar CSS'].includes(x.who)) out.push(`R14 ${x.who} draws Routes skipped without a Pod launch record`);
        for (const x of rows) { const dt = [...x.d.querySelectorAll('dt')].map(txt); if (x.r && (dt.indexOf('Routes skipped') !== dt.indexOf('Route') + 1)) out.push(`R14 ${x.who}: Routes skipped is not next to Route`); }
        // T16 (item 16): the take-over prompt and the quick panel as production builds them (index.html:157 and :183, passwords.js renderQuick)
        const PW = window.devRenovation.fixtures().passwords;
        for (const id of ['11.T-411', '11.T-750', '11.T-1440', '11.Q-411', '11.Q-750', '11.Q-1440']) { const vp = F(id), d = vp && vp.querySelector('.dlg[role="alertdialog"]'); if (!d) { out.push(`T16 ${id}: no take-over prompt`); continue; }
          if (txt(d.querySelector('h3')) !== 'An agent is working') out.push(`T16 ${id}: the prompt's title is “${txt(d.querySelector('h3'))}”`);
          const bs = [...d.querySelectorAll('.dlg-acts button')].map(txt); if (bs.join(' | ') !== 'Take over | Watch only | Cancel | Stop agents') out.push(`T16 ${id}: the prompt's buttons are ${bs.join(' | ')}`);
          if (!/is using the browser: .+ \(since \d\d:\d\d\)$/.test(txt(d.querySelector('p')))) out.push(`T16 ${id}: the prompt's message reads “${txt(d.querySelector('p'))}”`);
          if (!d.querySelector('label.cbx input[type="checkbox"]') || txt(d.querySelector('label.cbx')) !== "Don't ask again for 10 minutes") out.push(`T16 ${id}: no “Don't ask again for 10 minutes” checkbox`);
          if (!/Enter takes over · Esc cancels\. The gesture that opened this prompt is dropped\./.test(txt(d))) out.push(`T16 ${id}: no Enter/Esc note`);
          if (/#750|Take over the browser/.test(txt(d))) out.push(`T16 ${id}: the prompt still carries the deck's own wording`); }
        for (const id of ['11.Q-411', '11.Q-750', '11.Q-1440']) { const vp = F(id), q = vp && vp.querySelector('[data-quick-panel]'); if (!q) { out.push(`T16 ${id}: no quick panel`); continue; }
          const inp = q.querySelector('.qf-search input[type="search"]'); if (!inp || inp.value !== PW.quick.query) out.push(`T16 ${id}: the search is not prefilled with “${PW.quick.query}”`);
          if (txt(q.querySelector('.qf-ctx')) !== 'This tab ' + PW.quick.tab) out.push(`T16 ${id}: the tab line reads “${txt(q.querySelector('.qf-ctx'))}”`);
          const rows = q.querySelectorAll('.qf-row'); if (rows.length !== PW.quick.rows.length) out.push(`T16 ${id}: ${rows.length} rows`);
          for (const [i, r] of [...rows].entries()) { const want = PW.quick.rows[i], acts = [...r.querySelectorAll('.qf-acts button')].map(b => b.getAttribute('aria-label'));
            if (want.totp && txt(r.querySelector('.qf-code')) !== want.totp.code.slice(0, 3) + ' ' + want.totp.code.slice(3)) out.push(`T16 ${id}: the TOTP code reads “${txt(r.querySelector('.qf-code'))}”`);
            if (!acts.includes(`Copy the username of ${want.name}`) || !acts.includes(`Copy the password of ${want.name}`) || !acts.includes(`Fill ${want.name} into the tab`)) out.push(`T16 ${id}: row ${want.name} lacks copy or Fill (${acts.join(', ')})`); }
          if (txt(q.querySelector('.qf-more')) !== `Other accounts · ${PW.quick.others} ▸`) out.push(`T16 ${id}: the more line reads “${txt(q.querySelector('.qf-more'))}”`);
          const counts = [...q.querySelectorAll('.qf-needs .qf-count .badge')].map(txt).join(','), want = [PW.counts.waits, PW.counts.offers, PW.counts.certWarnings].join(',');
          if (counts !== want) out.push(`T16 ${id}: the Passwords counts are ${counts}, the sample's ${want}`);
          const all = q.querySelector('.qf-foot a'); if (!all || txt(all) !== 'All accounts →') out.push(`T16 ${id}: no “All accounts →” link`); }
        // W17 (item 17): Sign-ins shows the sample's waits, each with its expiry; the tabs, the chip and the panel use the same counts
        { const n = PW.counts, pend = PW.waits.filter(w => w.state === 'pending'), tabsWant = [n.waits, n.offers, n.accounts, n.certWarnings + n.certExceptions, n.proposals].join(','), chipWant = `${n.waits} sign-ins · ${n.proposals} proposal`;
          for (const f of document.querySelectorAll('#app [data-frame]')) { const vp = f.querySelector('.vp'); if (!vp) continue; const tabs = vp.querySelector('[aria-label="Passwords sections"]'); if (!tabs) continue; const fid = f.dataset.frame;
            const got = [...tabs.querySelectorAll('[role="tab"], a, button')].map(t => (txt(t).match(/(\d+)\s*$/) || [, '?'])[1]).join(','); if (got.replace(/\?/g, '') && got !== tabsWant && !got.split(',').every((g, i) => g === '?' || g === tabsWant.split(',')[i])) out.push(`W17 ${fid}: the tab counts are ${got}, the sample's ${tabsWant}`);
            if (!txt(vp.querySelector('.utb')).includes(chipWant)) out.push(`W17 ${fid}: the status chip does not read “${chipWant}”`);
            const waits = vp.querySelector('.pw-waits'); if (!waits) continue;
            const cards = waits.querySelectorAll('.wait-card'); if (cards.length !== pend.length) out.push(`W17 ${fid}: ${cards.length} wait cards for ${pend.length} pending waits`);
            if (!new RegExp(`^${pend.length} waiting on j3w1`).test(txt(waits.querySelector('.panel-hd .hd-l')))) out.push(`W17 ${fid}: the wait panel says “${txt(waits.querySelector('.panel-hd .hd-l'))}”`);
            for (const [i, cd] of [...cards].entries()) { const w = pend[i]; if (!w) break; if (txt(cd.querySelector('[data-wait-until]')) !== 'until ' + w.expires_at) out.push(`W17 ${fid}: wait ${w.request_id} shows “${txt(cd.querySelector('[data-wait-until]'))}”`);
              { const t = cd.querySelector('.wait-card-title'); if (!t || t.dataset.service !== w.service_label || t.dataset.account !== w.account_label || !txt(t).endsWith('· ' + w.account_label)) out.push(`W17 ${fid}: wait ${w.request_id} is titled “${txt(t)}”`); } }
            if (/illustrative|Default change|Open proposal/i.test(txt(waits))) out.push(`W17 ${fid}: the waits panel holds something that is not a sign-in wait`); } }
        // Q15 (item 15): below 900 px the quick-fill sheet runs edge to edge
        for (const id of ['11.Q-411', '11.Q-750']) { const vp = F(id), d = vp && vp.querySelector('.br-drawer.sheet'); if (!d) { out.push(`Q15 ${id}: no quick-fill sheet`); continue; }
          const v = vp.getBoundingClientRect(), r = d.getBoundingClientRect(), z = v.width / vp.offsetWidth; if (Math.abs(r.left - v.left) / z > 0.5 || Math.abs(v.right - r.right) / z > 0.5) out.push(`Q15 ${id}: the sheet runs ${((r.left - v.left) / z).toFixed(1)}–${((r.right - v.left) / z).toFixed(1)} of ${vp.offsetWidth} px`); }
        return out; });
      f325.push(...r); }
    // R14 in the shared engine and fixtures: the drawer row's words match production's table
    { const pages = html; for (const w of ["paused_agent: 'Route paused'", "soft_drained_agent: 'Route soft-drained'", "author_family: 'Same model family as the author'", "provider_refusal: 'Earlier provider refusal'"]) if (!pages.includes(w)) f325.push(`R14 the reason words lack ${w}`); }
    return { faults: f325, counts: v325 };
}

export async function compactKitLayout(page, { deckMode, kitScope }) {
    return page.evaluate(({ deckMode, kitScope }) => {
      const out = [], F = id => document.querySelector(`[data-frame="${id}"] .vp`), vis = e => { const b = e.getBoundingClientRect(); return b.width > 0 && b.height > 0 && getComputedStyle(e).visibility !== 'hidden'; };
      const txt = e => (e ? e.textContent : '').replace(/\s+/g, ' ').trim(), n = {};
      // K1: buttons, icon buttons, inputs and switches are drawn 24 px with 8 px padding on every screen and pointer; the small button 22 / 7
      n.k1 = 0;
      for (const f of document.querySelectorAll('#app [data-frame]')) { const vp = f.querySelector('.vp'); if (!vp) continue;
        for (const e of vp.querySelectorAll('.btn:not(.sm):not(.ibtn):not(.lrow-act):not(.utb-inbox):not(.to-ic), .ibtn:not(.sm):not(.lrow-act), .inp:not(textarea), .t-date-box, label.sw')) { if (!vis(e) || e.closest('.am3, .kbd-mock, .ph-dock, .split, .tg, [data-not-site], .utb, .sub-bar, .msg') || e.matches('.split > *')) continue;
          const z = e.currentCSSZoom || 1, h = e.getBoundingClientRect().height / z, cs = getComputedStyle(e); n.k1++;
          const hit = cs.borderTopColor === 'rgba(0, 0, 0, 0)' && vp.hasAttribute('data-touch') && e.matches('.inp') ? parseFloat(cs.borderTopWidth) + parseFloat(cs.borderBottomWidth) : 0;   // a touch field's clear border is its hit area; its drawn box is the padding box
          if (Math.abs(h - hit - 24) > 0.5 && !(e.matches('.inp') && e.closest('.t-date-box, .t-sel'))) out.push(`K1 ${f.dataset.frame}: ${e.className.toString().split(' ')[0]} “${txt(e).slice(0, 16) || e.getAttribute('aria-label') || ''}” is ${(h - hit).toFixed(1)} px, not 24`);
          if (e.matches('.btn:not(.ibtn)') && Math.abs(parseFloat(cs.paddingLeft) - 8) > 0.5) out.push(`K1 ${f.dataset.frame}: a button has ${cs.paddingLeft} padding, not 8px`);
          if (parseFloat(cs.fontSize) !== 12 && !e.matches('.ibtn, label.sw')) out.push(`K1 ${f.dataset.frame}: a control's text is ${cs.fontSize}, not 12px`); }
        for (const e of vp.querySelectorAll('.btn.sm:not(.ibtn)')) { if (!vis(e) || e.closest('.am3, .tg, [data-not-site]')) continue; const z = e.currentCSSZoom || 1, h = e.getBoundingClientRect().height / z, cs = getComputedStyle(e);
          if (Math.abs(h - 22) > 0.5 || Math.abs(parseFloat(cs.paddingLeft) - 7) > 0.5) out.push(`K1 ${f.dataset.frame}: a small button is ${h.toFixed(1)} px with ${cs.paddingLeft}, not 22 / 7`); } }
      if (deckMode && n.k1 < 400) out.push(`K1 measured only ${n.k1} controls`);
      // K2: page tabs 24 px with 8 px padding; a tab with a count keeps its glyph
      n.k2 = 0;
      for (const t of document.querySelectorAll('#app .vp .sub-tab')) { if (!vis(t)) continue; n.k2++; const z = t.currentCSSZoom || 1, h = t.getBoundingClientRect().height / z, cs = getComputedStyle(t), fid = t.closest('[data-frame]')?.dataset.frame || 'page';
        if (Math.abs(h - 24) > 0.5) out.push(`K2 ${fid}: the tab “${txt(t)}” is ${h.toFixed(1)} px, not 24`);
        const word = t.querySelector('.tw'), glyphOnly = !!word && getComputedStyle(word).display === 'none' && t.closest('.sub-bar.d10-tabs'), want = glyphOnly ? '4px' : '8px'; if (glyphOnly) n.k2glyph = (n.k2glyph || 0) + 1;
        if (cs.paddingLeft !== want || cs.paddingRight !== want) out.push(`K2 ${fid}: the tab “${txt(t)}” has ${cs.paddingLeft} / ${cs.paddingRight} padding, not ${want}${glyphOnly ? ' (D10 glyph tab)' : ''}`);
        if (/\d/.test(txt(t)) && !t.querySelector('svg, use, .gl, [class*="glyph"], i')) out.push(`K2 ${fid}: the tab “${txt(t)}” with a count lost its glyph`); }
      if (deckMode && n.k2 < 200) out.push(`K2 measured only ${n.k2} tabs`);
      // K3: the tooltip is 4 / 8 with no shadow
      n.k3 = 0;
      for (const t of document.querySelectorAll('#app .tip')) { const cs = getComputedStyle(t); n.k3++;
        if (cs.paddingTop !== '4px' || cs.paddingBottom !== '4px' || cs.paddingLeft !== '8px' || cs.paddingRight !== '8px') out.push(`K3 a tooltip has padding ${cs.padding}, not 4px 8px`);
        if (cs.boxShadow !== 'none') out.push(`K3 a tooltip has a shadow (${cs.boxShadow})`); }
      if (kitScope && !n.k3) out.push('K3 no tooltip was measured');
      // K4: the disclosure summary is 24 px; the right-hand note stays
      n.k4 = 0; let notes = 0;
      for (const s of document.querySelectorAll('#app .vp .disc > summary')) { if (!vis(s)) continue; n.k4++; const z = s.currentCSSZoom || 1, h = s.getBoundingClientRect().height / z, fid = s.closest('[data-frame]')?.dataset.frame || 'page';
        if (getComputedStyle(s).minHeight !== '24px') out.push(`K4 ${fid}: a disclosure summary has min-height ${getComputedStyle(s).minHeight}, not 24px`);
        if (h < 23.5 || (h > 24.5 && txt(s).length < 30 && !s.querySelector('.sum-r'))) out.push(`K4 ${fid}: the disclosure “${txt(s).slice(0, 24)}” is ${h.toFixed(1)} px`);
        if (s.querySelector('.sum-r')) notes++; }
      if (deckMode && n.k4 < 20) out.push(`K4 measured only ${n.k4} disclosures`);
      if (deckMode && !notes) out.push('K4 no disclosure keeps its right-hand note');
      n.k4notes = notes;
      const css = [...document.styleSheets].flatMap(sheet => {
        try { return [...sheet.cssRules]; } catch { return []; }
      }).map(rule => rule.cssText).join('\n');
      if (typeof window.CEUI?.scrollMount === 'function') {
        const host = document.createElement('div');
        const probe = document.createElement('div');
        const contents = document.createElement('div');
        probe.className = 't-scroll';
        Object.assign(probe.style, { width: '80px', height: '48px', overflow: 'auto' });
        contents.style.height = '240px';
        probe.append(contents);
        host.append(probe);
        document.body.append(host);
        try {
          window.CEUI.scrollMount(probe);
          const native = getComputedStyle(probe, '::-webkit-scrollbar');
          const thumb = probe.nextElementSibling?.querySelector('.is-v .j3-sa-thumb');
          const style = thumb && getComputedStyle(thumb);
          if (probe.dataset.j3Scroll !== 'overlay' || !thumb) out.push('K6 overlay rails did not mount');
          if (native.display !== 'none' || native.width !== '0px' || native.height !== '0px'
              || probe.offsetWidth !== probe.clientWidth) out.push('K6 the overlay reserves a native scrollbar gutter');
          if (!style || style.borderTopLeftRadius !== '999px'
              || style.backgroundColor !== 'rgb(200, 26, 26)' || style.opacity !== '0') {
            out.push('K6 expected the red, rounded overlay thumb to be hidden at rest');
          }
          if (!/@media \(hover: none\)[^]*\.j3-sa-rails\s*\{\s*display:\s*none/.test(css)) {
            out.push('K6 touch does not restore system scrollbars');
          }
          n.k6 = { mode: 'overlay', radius: style?.borderTopLeftRadius, restOpacity: style?.opacity };
        } finally {
          host.remove();
        }
      } else {
        // K6: the pill scrollbar, from the stylesheet and the computed style
        const el = document.querySelector('.t-scroll') || document.documentElement, g = ps => getComputedStyle(el, ps);
        const sb = g('::-webkit-scrollbar'), th = g('::-webkit-scrollbar-thumb'), bt = g('::-webkit-scrollbar-button'), tr = g('::-webkit-scrollbar-track');
        if (sb.width !== '8px' || sb.height !== '8px') out.push(`K6 the scrollbar is ${sb.width} × ${sb.height}, not 8px`);
        if (bt.display !== 'none') out.push(`K6 the scrollbar buttons are shown (${bt.display})`);
        if (th.borderTopWidth !== '2px' || th.borderTopColor !== 'rgba(0, 0, 0, 0)' || th.borderTopStyle !== 'solid') out.push(`K6 the thumb's border is ${th.borderTopWidth} ${th.borderTopStyle} ${th.borderTopColor}, not 2px solid transparent`);
        if (th.borderTopLeftRadius !== '999px') out.push(`K6 the thumb's radius is ${th.borderTopLeftRadius}, not 999px`);
        if (th.backgroundClip !== 'padding-box') out.push(`K6 the thumb's background clip is ${th.backgroundClip}, not padding-box`);
        if (th.backgroundColor !== 'rgb(200, 26, 26)') out.push(`K6 the thumb is ${th.backgroundColor}, not #c81a1a`);
        if (tr.backgroundColor !== 'rgb(0, 0, 0)') out.push(`K6 the track is ${tr.backgroundColor}, not black`);
        if (!/::-webkit-scrollbar-thumb:hover[^{]*\{ background-color: var\(--sb-thumb-hover\)/.test(css)) out.push('K6 the thumb under the pointer is not --sb-thumb-hover');
        n.k6 = { width: sb.width, radius: th.borderTopLeftRadius, clip: th.backgroundClip, buttons: bt.display };
      }
      if (!/@supports not selector\(::-webkit-scrollbar\)[^]*scrollbar-width: thin/.test(css)) out.push('K6 the Firefox thin scrollbar fallback is gone');
      if (!/@media \(forced-colors: active\)[^]*scrollbar-color: auto/.test(css)) out.push('K6 forced colours no longer restore system scrollbars');
      return { out, n };
    }, { deckMode, kitScope });
}
