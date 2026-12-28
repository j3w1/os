
(() => {
  const { PROV_PATH, provIc, ic, GLYPH, toneCls, sgName, sg, sgPlain, RM, RM_RE, rm, rmR, st, badge, kindInline, gitSym, diff, esc, raw, url, useSink, setMarkup, LANES, laneOf, repo, iss, DEFAULTS, tierOf, isTouch, PLACES, INBOX_KIND_WORD, inboxKindWord, inboxCount, inboxName, inboxList, topBar, utbStatusTips, tabStrip, wbTabs, pwTabs, filesTabs, tSelect, MON, DOW, dShort, dateCal, datePicker, listRow, listRows, timeline, stackBar, toolbar, btnIc, KEEP_WORD, SEND_WORD, SEND_QUIET, copyBtn, copyFeedback, copyRun, scrollArea, scrollMount, money, moneyFmt, moneyBars, choice, choicePick, choiceLayout, thumb, lightbox, range2, range2Text, range2Sync, docEditor, docCount, docEdSync, WAIT_CAP_MIN, waitCap, HIT_PX, hitLayout, hitCells, kitOn, versionRow, barChart, LAT, LAT_LINKS, LAT_STREAM, LAT_RUN, latSample, latNext, latStats, latMax, latMiniMax, latPath, latNow, latMeter, latStrip, latChip, latDraw, latTick, latMount } = window.CEUI;
  const AM_ROLES = { director: ['Director', '★', 'std'], concierge: ['OM Hermes', '◈', 'std'], lead: ['Lead', '◆', 'std'], coordinator: ['Coordinator', '◎', 'obj'], analyst: ['Analyst', '△', 'obj'], designer: ['Designer', '✎', 'dsp'], scout: ['Scout', '⌕', 'dsp'], builder: ['Builder', '⚒', 'dsp'], reviewer: ['Reviewer', '✓', 'dsp'] };
  // v3.2.3 (item 11, #797): unknown, a seat that reports no live state (a Lab seat) or a status word the map does not know; never idle
  const ownerName = () => globalThis.window?.CEUI?.deployment?.owner || 'owner';
  const AM_STATES = { working: 'working', review: 'in review', get you() { return `waiting on ${ownerName()}`; }, waiting: 'waiting', idle: 'idle', finished: 'finished', queued: 'queued', failed: 'failed', unknown: 'state not reported' };
  // D74: each state has its own glyph, drawn as the shape of that name (see sg in the helpers)
  const AM_SGK = { working: 'working', review: 'review', you: 'warn', waiting: 'queued', idle: 'neutral', finished: 'ok', queued: 'queued', failed: 'danger', unknown: 'unknown' };
  const amSg = k => sgPlain(AM_SGK[k] || 'neutral', 'is-ch');
  const AM_HOLLOW = new Set(['idle', 'queued', 'unknown']);
  // a node's state word: an unknown seat whose status word the map does not know carries words = 'state not recognised' (as the live map sets it)
  const amWord = n => n.waitReason ? `waiting: ${n.waitReason}` : n.st === 'unknown' && n.words ? n.words : AM_STATES[n.st] || AM_STATES.unknown;
  // the word before a node's time: an unknown seat's time is when it was last read, not when its state began
  const amTimeWord = n => n.st === 'unknown' ? 'last read' : 'since';
  const AM_RCLS = { director: 'director', concierge: 'concierge', lead: 'lead', coordinator: 'coord', analyst: 'analyst', designer: 'designer', scout: 'scout' };
  /* ==========================================================================
     AGENT MAP · MODEL
     ========================================================================== */
  // v3.2 · B: an agent that says working and has printed nothing for 10 minutes needs a look, so it is never folded away
  const amAtt = n => n.st === 'you' || n.st === 'failed' || !!n.silent || (n.kids || []).some(amAtt);
  function amModel(data, collapsed = new Set(), partial = new Set(), keepIds = new Set(), opened = new Set()) {
    const byId = new Map(), parent = new Map(), kidsOf = new Map();
    const reg = (n, p) => { byId.set(n.id, n); if (p) parent.set(n.id, p.id); kidsOf.set(n.id, (n.kids || []).map(k => k.id)); (n.kids || []).forEach(k => reg(k, n)); };
    reg(data.director, null);
    // v3.2.14 (items 13 & 15): OM Hermes service seat + unresolved-parent orphans routed into their role zone under Director; never dropped
    const conc = !data.concierge ? [] : Array.isArray(data.concierge) ? [...data.concierge] : [data.concierge];
    const analysts = [...(data.analysts || [])], scouts = [...(data.scouts || [])], leads = [...(data.leads || [])];
    const ORPHAN_ZONES = {
      designer: ['designers', '✎', 'DESIGNERS', 'r-designer'],
      builder: ['builders', '⚒', 'BUILDERS', 'r-worker'],
      reviewer: ['reviewers', '✓', 'REVIEWERS', 'r-worker'],
      coordinator: ['coordinators', '◎', 'COORDINATORS', 'r-coord'],
    };
    const extraZones = new Map();
    for (const rawO of (data.orphans || [])) {
      const o = rawO.parentNotRecorded ? rawO : { ...rawO, parentNotRecorded: true };
      if (o.role === 'scout') scouts.push(o);
      else if (o.role === 'analyst') analysts.push(o);
      else if (o.role === 'concierge') conc.push(o);
      else if (o.role === 'lead') leads.push(o);
      else {
        const meta = ORPHAN_ZONES[o.role] || ['other', '▪', 'AGENTS', 'r-worker'];
        if (!extraZones.has(meta[0])) extraZones.set(meta[0], { meta, list: [] });
        extraZones.get(meta[0]).list.push(o);
      }
    }
    const extraNodes = [...extraZones.values()].flatMap(v => v.list);
    const top = [...conc, ...analysts, ...scouts, ...extraNodes, ...leads];
    top.forEach(n => reg(n, data.director));
    kidsOf.set(data.director.id, top.map(n => n.id));
    const all = n => [n, ...(n.kids || []).flatMap(all)];
    const count = ns => { const c = { n: ns.length }; for (const x of ns) c[x.st] = (c[x.st] || 0) + 1; return c; };
    const unit = n => ({ node: n, kids: collapsed.has(n.id) ? [] : (n.kids || []), hidden: collapsed.has(n.id) ? (n.kids || []).length : 0, sum: count((n.kids || []).flatMap(all)) });
    const zones = [];
    if (conc.length) zones.push({ key: 'concierge', glyph: '◈', name: 'CONCIERGE', rcls: 'r-concierge', service: true, units: conc.map(unit), sum: count(conc.flatMap(all)) });
    if (analysts.length) zones.push({ key: 'analysts', glyph: '△', name: 'ANALYSTS', rcls: 'r-analyst', units: analysts.map(unit), sum: count(analysts.flatMap(all)) });
    if (scouts.length) zones.push({ key: 'scouts', glyph: '⌕', name: 'SCOUTS', rcls: 'r-scout', units: scouts.map(unit), sum: count(scouts.flatMap(all)) });
    for (const { meta: [key, glyph, name, rcls], list } of extraZones.values()) {
      zones.push({ key, glyph, name, rcls, units: list.map(unit), sum: count(list.flatMap(all)) });
    }
    for (const l of leads) {
      const sub = (l.kids || []).flatMap(all), col = collapsed.has(l.id);
      zones.push({ key: 'lane:' + l.id, lane: l.ln, head: l, units: col ? [] : (l.kids || []).map(unit), hidden: col ? sub.length : 0, sum: count(data.complete ? [l, ...sub] : sub) });
    }
    const real = byId.size;
    // D58, last step of folding: a zone keeps the agents that need j3w1 (and the open agent's line) and folds the rest.
    // A repository shows the count on its lead; Analysts and Scouts get a zone tile that opens them.
    const stay = n => amAtt(n) || keepIds.has(n.id) || all(n).some(x => keepIds.has(x.id)), foldOf = new Map();   // folded agent → its zone tile
    for (const z of zones) {
      if (!partial.has(z.key) || !z.units.length) continue;
      let cut = z.units.filter(u => !stay(u.node)).flatMap(u => all(u.node));
      z.units = z.units.filter(u => stay(u.node)).map(u => { if (opened.has(u.node.id)) return u; const out = u.kids.filter(k => !stay(k)).flatMap(all); cut = cut.concat(out); return out.length ? { ...u, kids: u.kids.filter(stay), hidden: u.hidden + out.length } : u; });
      if (!cut.length) continue;
      if (z.head) { z.hidden = (z.hidden || 0) + cut.length; continue; }
      const m = { id: 'more:' + z.key, more: true, role: 'more', glyph: z.glyph, rcls: z.rcls, title: z.name[0] + z.name.slice(1).toLowerCase(), st: 'idle', since: '', model: '', effort: '', prov: 'claude' };
      z.fold = { node: m, n: cut.length, sum: z.sum }; byId.set(m.id, m); parent.set(m.id, data.director.id); for (const c of cut) foldOf.set(c.id, m.id);
      if (!z.units.length) { z.head = m; z.hidden = cut.length; }
    }
    return { data, dir: data.director, zones, byId, parent, kidsOf, total: real, foldOf };
  }
  const amAncestors = (M, id) => { const out = []; let p = M.parent.get(id); while (p) { out.push(p); p = M.parent.get(p); } return out; };
  const amDesc = (M, id) => (M.kidsOf.get(id) || []).flatMap(k => [k, ...amDesc(M, k)]);

  /* ==========================================================================
     AGENT MAP · LAYOUT ENGINE
     Three compositions (stack · crown · spine) at three levels of detail; the
     engine lays each out for the space it has and keeps the best score:
     no horizontal overflow (hard), fit the height, little empty canvas,
     short connections, as much detail as fits.
     ========================================================================== */
  const AMK_STD = { PAD: 10, CG: 12, RG: 12, IND: 16, G: 6, ZG: 14, VG: 14, BUS: 14, LBL: 22, HUBW: 252, HUBH: 56, WG: 30 };
  // D58: on a phone, when the standard spacing does not fit the first screen, the stack is laid out once more with tighter gaps
  // a packet's flight time follows the length of its route: 2.2 ms per px, never under 450 ms, never over 1100 ms
  // D72: slower. 5.5 ms a pixel, never under 1.2 s, never over 2.8 s (v3.1 was 2.2 ms a pixel, 0.45 to 1.1 s)
  const amPacketMs = len => Math.round(Math.max(1200, Math.min(2800, len * 5.5)));
  const AM_FLY_MAX = 2;   // D72: never more than two packets in flight on one map; a third event lands at once, without travelling
  // C30 · #669 (Seat health badges): a seat's health is separate from its state. One mark (v3.2.3: absent; the CLI mark is parked), in the warn tone, on a Director or Lead.
  const AM_HEALTH = { absent: ['absent', 'Recorded running · tab absent', 'tab absent', 'The role record says this seat is running, but Orca shows no tab for it.'] };
  // the mark: its shape and short words on a wide row, the shape alone on a narrow one, the full words in the drawer (full); the full
  // words are its name either way. v3.2.7 (D92): a tooltip only where the mark shows less than its name, never one that repeats it.
  const amHealth = (n, words = true, full = false) => { const h = n.health && Object.hasOwn(AM_HEALTH, n.health) && AM_HEALTH[n.health]; if (!h) return ''; const shown = words ? (full ? h[1] : h[2]) : '';
    return `<span class="hb t-warn" role="img" aria-label="${h[1]}"${shown === h[1] ? '' : ` data-tip="${h[1]}"`} data-health="${esc(n.health)}">${sgPlain(h[0], 'is-ch')}${shown ? `<span>${shown}</span>` : ''}</span>`; };
  // a seat with a health mark never shrinks to a chip: a chip has only the title row, and the mark never rides that row
  // (v3.2.5: leaves too; until v3.2.4 touch drew every leaf as a line, which hid that leaves skipped this)
  const amTier = (n, t) => (n.health || n.fb || n.silent) && t === 'chip' ? 'line' : t;
  // v3.2 · B · the route as text, and the two marks beside a state: silent (warn tone, with its minutes) and fallback (info tone).
  // Both are status roles with a glyph of their own (⧖ and ↳), never a new colour. The full sentence is the mark's name and tooltip.
  const AM_SILENT_MIN = 10;
  const amRouteText = n => n.model ? `${n.model} · ${n.effort}` : '';
  const amCountOthers = M => [...M.byId.values()].filter(n =>
    !n.more && n.role !== 'director').length;
  const amFbWords = n => n.fb ? `Fallback route: asked for ${n.req.model} · ${n.req.effort}, runs on ${n.model} · ${n.effort}. ${n.fb.reason}` : '';
  const amSilentWords = n => n.silent ? `Silent: working, but no output for ${n.silent} minutes (last output ${n.lastOut})` : '';
  const amSilent = (n, words = true) => n.silent >= AM_SILENT_MIN && n.st === 'working' ? `<span class="rk t-warn" role="img" aria-label="${esc(amSilentWords(n))}" data-tip="${esc(amSilentWords(n))}" data-route-mark="silent">${sgPlain('silent', 'is-ch')}<span>${words ? 'silent ' : ''}${esc(n.silent)}m</span></span>` : '';
  const amFallback = (n, words = true) => n.fb ? `<span class="rk t-info" role="img" aria-label="${esc(amFbWords(n))}" data-tip="${esc(amFbWords(n))}" data-route-mark="fallback">${sgPlain('fallback', 'is-ch')}${words ? '<span>fallback</span>' : ''}</span>` : '';
  const AMK_TIGHT = { ...AMK_STD, PAD: 6, G: 4, ZG: 8, VG: 8, BUS: 8 };
  let AMK = AMK_STD;
  let AM_CH = 7.23;
  function amMeasure() {
    try { const cx = document.createElement('canvas').getContext('2d'); cx.font = `12px ${getComputedStyle(document.documentElement).getPropertyValue('--mono')}`; const w = cx.measureText('0000000000').width / 10; if (w > 4) AM_CH = w; } catch (e) { /* keep default */ }
  }
  const amTiers = (d, touch, complete) => {
    const t = d >= 3 ? { head: 'card', top: 'card', leaf: 'card' } : d === 2 ? { head: 'card', top: 'card', leaf: 'line' } : d === 1 ? { head: 'line', top: 'line', leaf: 'chip' } : { head: 'line', top: 'chip', leaf: 'chip' };
    // v3.2.5 (item 6, D87): the tiers follow the room only, never the pointer; touch adds hit areas and nothing else (amHitAreas)
    const base = d >= 3 ? 252 : d === 2 ? 236 : d === 1 ? 204 : 176;
    return complete ? { head: 'card', top: 'card', leaf: 'card', base, complete } : { ...t, base };
  };
  /* v3.2.5 (item 6, D87; the Analyst's ruling msg_d4a9eec0e085) · on touch a node keeps its desktop size and reaches 44 × 44 screen px
     through an invisible hit area (.am3-hit, shown only on touch). The areas are laid out by the kit's hitLayout, the rule every
     control follows: 44 px centred and moved clear of its neighbours, or, where nodes sit closer, its whole cell up to the middle of
     the gap, so two areas meet and never overlap (j3w1: "A: stay compact"). rs: the node boxes in canvas px; z: the canvas zoom (44
     screen px is 44 / z canvas px); W × H: the canvas, which no area leaves. Returns, per node, how far its area reaches past each
     side: { t, r, b, l }. */
  const AM_HIT = 44;
  function amHitAreas(rs, z = 1, W = Infinity, H = Infinity) {
    const n = AM_HIT / (z || 1), items = rs.map(r => ({ box: { x1: r.x, y1: r.y, x2: r.x + r.w, y2: r.y + r.h }, fixed: false, layer: null, need: { x: Math.max(n, r.w), y: Math.max(n, r.h) } }));
    hitLayout(items, W, H);
    return items.map(({ box: b, hit: q }) => ({ t: b.y1 - q.y1, r: q.x2 - b.x2, b: q.y2 - b.y2, l: b.x1 - q.x1 }));
  }

  const amTitleW = n => (n.title.length + (n.role === 'coordinator' && n.issue ? n.issue.length + 1 : 0)) * AM_CH;
  // a card also has to hold its route row (provider mark, model · effort) and state word on one line without clipping
  const amNeedW = (n, tier) => {
    const CW = AM_CH, glyphW = 13.2 + 4;
    const r1 = 11 + 14 + 5 + amTitleW(n) + (tier === 'chip' ? 6 + 14 : 0) + 10;
    const r2 = tier === 'chip' ? 0 : 11 + glyphW + amWord(n).length * CW + 10;
    const r3 = tier === 'card' && n.model ? 11 + 15 + (amRouteText(n).length + (n.fb ? 14 : 0)) * CW + 16 : 0;
    return Math.ceil(Math.max(r1, r2, r3));
  };
  const amNodeH = (n, tier, w) => {
    const base = tier === 'chip' ? 28 : tier === 'line' ? 44 : 62;
    const avail = Math.max(40, w - (11 + 14 + 5 + 9 + (tier === 'chip' ? 20 : 0)));
    return base + (Math.max(1, Math.ceil(amTitleW(n) / avail)) - 1) * 16;
  };
  // v3.2.14 (item 14): Director hub grows to fit its title, status/count row, and route row without clipping at any width or detail level
  function amHubBox(M, maxW = Infinity) {
    const n = M.dir, CW = AM_CH, glyphW = 13.2 + 4, chrome = 10 + 24 + 10 + 12;
    const cnt = amCountOthers(M);
    const word = amWord(n), when = n.st === 'unknown' && n.since ? `${amTimeWord(n)} ${n.since}` : (n.since || '');
    const r1W = 8 * CW * 1.2 + 8;
    const marksW = (n.health ? glyphW + AM_HEALTH[n.health][2].length * CW + 8 : 0) + (n.silent >= AM_SILENT_MIN && n.st === 'working' ? glyphW + (8 + String(n.silent).length) * CW + 8 : 0) + (n.fb ? glyphW + 8 * CW + 8 : 0);
    const hsParts = [glyphW + word.length * CW + marksW, when ? when.length * CW : 0, `${cnt} ${M.data.complete ? "other cards" : "agents"}`.length * CW].filter(Boolean);
    const r2W = hsParts.reduce((a, b) => a + b, 0) + Math.max(0, hsParts.length - 1) * 8;
    const r3W = n.model ? 15 + (amRouteText(n).length + (n.fb ? 14 : 0)) * CW + 4 : 0;
    const need = Math.ceil(chrome + Math.max(r1W, r2W, r3W) + 10);
    const w = Math.min(maxW, Math.max(AMK.HUBW, need));
    const avail = Math.max(40, w - chrome);
    let hsLines = 1, lineW = 0;
    for (const pw of hsParts) { if (lineW && lineW + 8 + pw > avail) { hsLines++; lineW = pw; } else lineW = lineW ? lineW + 8 + pw : pw; }
    const rows = 1 + hsLines + (n.model || M.data.complete ? 1 : 0);
    return { w, h: Math.max(AMK.HUBH, rows * 16 + 16) };
  }
  function amLayUnit(u, w, T) {
    const K = AMK, items = [], edges = [], tt = amTier(u.node, T.top), th = amNodeH(u.node, tt, w);
    items.push({ n: u.node, x: 0, y: 0, w, h: th, tier: tt, hidden: u.hidden, sum: u.sum });
    let y = th;
    if (u.kids.length) {
      const aw = w - K.IND, need = Math.min(aw, Math.max(...u.kids.map(k => amNeedW(k, amTier(k, T.leaf))), 132));
      if (T.complete && u.kids.some(k => k.kids?.length)) {
        for (const node of u.kids) {
          y += K.G;
          const child = amLayUnit({ node, kids: node.kids || [] }, aw, { ...T, top: T.leaf });
          const mid = y + child.items[0].h / 2;
          edges.push({ from: u.node.id, to: node.id, pts: [[7, th], [7, mid], [K.IND, mid]] });
          for (const it of child.items) items.push({ ...it, x: K.IND + it.x, y: y + it.y });
          for (const e of child.edges) edges.push({ ...e, pts: e.pts.map(([x, dy]) => [K.IND + x, y + dy]) });
          y += child.h;
        }
        return { h: y, items, edges };
      }
      const cols = Math.max(1, Math.min(u.kids.length, Math.floor((aw + K.G) / (need + K.G)))), kw = (aw - (cols - 1) * K.G) / cols;
      if (cols === 1) {
        for (const k of u.kids) { y += K.G; const kt = amTier(k, T.leaf), h = amNodeH(k, kt, kw); items.push({ n: k, x: K.IND, y, w: kw, h, tier: kt }); edges.push({ from: u.node.id, to: k.id, pts: [[7, th], [7, y + h / 2], [K.IND, y + h / 2]] }); y += h; }
      } else {
        for (let r = 0; r * cols < u.kids.length; r++) {
          const row = u.kids.slice(r * cols, r * cols + cols); y += 12; const by = y - 6, rh = Math.max(...row.map(k => amNodeH(k, amTier(k, T.leaf), kw)));
          row.forEach((k, i) => { const x = K.IND + i * (kw + K.G); items.push({ n: k, x, y, w: kw, h: rh, tier: amTier(k, T.leaf) }); edges.push({ from: u.node.id, to: k.id, pts: [[7, th], [7, by], [x + 10, by], [x + 10, y]] }); });
          y += rh;
        }
      }
    }
    return { h: y, items, edges };
  }
  const amZoneMin = (z, T) => {
    let need = T.base;
    for (const u of z.units) { need = Math.max(need, amNeedW(u.node, T.top) + AMK.RG); }
    return Math.min(300, need);
  };
  const amZoneW = (k, cw) => k * cw + (k - 1) * AMK.CG + 2 * AMK.PAD;
  // one zone = label or head node, a bus under it, k columns of units each fed by a rail
  function amLayZone(z, w, k, T, entry = 'L') {
    const K = AMK, P = K.PAD, items = [], edges = [];
    let y = P, headMid = 0, headBottom = 0, label = null;
    if (z.head) { const hh = amNodeH(z.head, amTier(z.head, T.head), w - 2 * P); items.push({ n: z.head, x: P, y, w: w - 2 * P, h: hh, tier: amTier(z.head, T.head), head: true, hidden: z.hidden, sum: z.sum }); headMid = y + hh / 2; y += hh; headBottom = y; }
    else if (z.fold) { const hh = amNodeH(z.fold.node, 'line', w - 2 * P); items.push({ n: z.fold.node, x: P, y, w: w - 2 * P, h: hh, tier: 'line', head: true, hidden: z.fold.n, sum: z.fold.sum }); y += hh; }
    else { label = { x: P, y: P }; y += K.LBL; }
    const busY = y + K.BUS / 2;
    let h = y + P;
    // a zone tile above kept agents hangs on the same bus as they do
    if (z.fold && !z.head && z.units.length) edges.push({ from: 'director', to: z.fold.node.id, top: true, pts: [[entry === 'R' ? w : 0, busY], [P + 14, busY], [P + 14, y]] });
    if (z.units.length) {
      y += K.BUS;
      const cw = (w - 2 * P - (k - 1) * K.CG) / k, lu = z.units.map(u => amLayUnit(u, cw - K.RG, T));
      const total = lu.reduce((a, b) => a + b.h + K.G + 2, 0), target = total / k;
      let ci = 0, acc = 0, maxH = 0;
      const src = z.head ? z.head.id : 'director';
      lu.forEach((L, i) => {
        if (acc > 0 && acc + L.h * 0.6 > target && ci < k - 1) { ci++; acc = 0; }
        const colX = P + ci * (cw + K.CG), ox = colX + K.RG, oy = y + acc, rail = colX + 5;
        for (const it of L.items) items.push({ ...it, x: it.x + ox, y: it.y + oy });
        for (const e of L.edges) edges.push({ ...e, pts: e.pts.map(([px, py]) => [px + ox, py + oy]) });
        const ty = oy + L.items[0].h / 2;
        const pre = z.head ? [[P + 5, headBottom], [P + 5, busY]] : [[entry === 'R' ? w : 0, busY]];
        edges.push({ from: src, to: z.units[i].node.id, top: !z.head, pts: [...pre, [rail, busY], [rail, ty], [ox, ty]] });
        acc += L.h + K.G + 2; maxH = Math.max(maxH, acc);
      });
      h = y + maxH - K.G - 2 + P;
    }
    return { w, h, items, edges, label, busY, headMid };
  }
  const amOut = W => ({ W, items: [], edges: [], regions: [], labels: [], hub: null, h: 0 });
  function amPlace(out, z, x, y, L, prefix) {
    for (const it of L.items) out.items.push({ ...it, x: it.x + x, y: it.y + y, zone: z.key, lane: z.lane });
    for (const e of L.edges) { const pts = e.pts.map(([px, py]) => [px + x, py + y]); out.edges.push({ from: e.from, to: e.to, lane: e.top ? undefined : z.lane, pts: e.top ? [...prefix, ...pts] : pts }); }
    out.regions.push({ key: z.key, x, y, w: L.w, h: L.h, lane: z.lane });
    if (L.label) out.labels.push({ key: z.key, z, x: x + L.label.x, y: y + L.label.y, w: L.w - 2 * AMK.PAD });
  }
  const amCols = (avail, cm, n) => Math.max(1, Math.min(Math.max(1, n), Math.floor((avail - 2 * AMK.PAD + AMK.CG) / (cm + AMK.CG))));
  // quiet lanes (a lead with no open work) are tiles, packed together instead of taking a column each
  function amQuietTiles(out, quiet, x, y, w, per, T, trunk, railX) {
    const tw = (w - (per - 1) * 8) / per, tl = trunk[trunk.length - 1], tier = T.head === 'card' && !T.complete ? 'line' : T.head;
    for (let r = 0; r * per < quiet.length; r++) {
      const row = quiet.slice(r * per, r * per + per), by = y - 6, rh = Math.max(...row.map(z => amNodeH(z.head, tier, tw)));
      row.forEach((z, i) => { const tx = x + i * (tw + 8);
        out.items.push({ n: z.head, x: tx, y, w: tw, h: rh, tier, head: true, tile: true, hidden: z.hidden, sum: z.sum, zone: z.key, lane: z.lane });
        out.edges.push({ from: 'director', to: z.head.id, pts: [...trunk, [railX, tl[1]], [railX, by], [tx + 12, by], [tx + 12, y]] }); });
      y += rh + 12;
    }
    return y - 12;
  }
  // STACK: Director on top (with OM Hermes service seat beside it when wide), a trunk rail down the left, zones shelf-packed in rows beside it.
  // On a phone every zone is a full row; wider, zones keep their natural width and share rows.
  function amStack(M, W, d, touch) {
    const K = AMK, SP = W < 600 ? 8 : 12, T = amTiers(d, touch, M.data.complete), out = amOut(W), wide = W >= 700;
    const hbBox = amHubBox(M, W - 2 * SP);
    const concZ = M.zones.find(z => z.key === 'concierge' && !z.head && !z.fold && z.units.length === 1 && !z.units[0].kids.length);
    const concSingle = concZ ? concZ.units[0].node : null;
    const concTier = concSingle ? amTier(concSingle, T.head) : null;
    const concW = concSingle ? Math.max(180, amNeedW(concSingle, concTier)) : 0;
    const concBeside = !!(concSingle && wide && hbBox.w + 16 + concW <= W - 2 * SP);
    out.hub = wide ? { x: SP, y: SP, w: hbBox.w, h: hbBox.h } : { x: SP, y: SP, w: W - 2 * SP, h: hbBox.h };
    let topB = SP + hbBox.h;
    if (concBeside) {
      const ch = amNodeH(concSingle, concTier, concW), cy = SP + Math.round((hbBox.h - ch) / 2);
      out.items.push({ n: concSingle, x: SP + hbBox.w + 16, y: cy, w: concW, h: ch, tier: concTier, zone: 'concierge' });
      out.edges.push({ from: M.dir.id, to: concSingle.id, pts: [[SP + hbBox.w, SP + hbBox.h / 2], [SP + hbBox.w + 16, SP + hbBox.h / 2]] });
      topB = Math.max(topB, cy + ch);
    }
    const tx = SP + 7, zx = SP + 18, zw = W - SP - zx, hb = SP + hbBox.h; let y = topB + K.VG;
    if (concSingle && !concBeside) {
      const ch = amNodeH(concSingle, concTier, zw);
      out.items.push({ n: concSingle, x: zx, y, w: zw, h: ch, tier: concTier, zone: 'concierge' });
      out.edges.push({ from: M.dir.id, to: concSingle.id, pts: [[tx, hb], [tx, y + ch / 2], [zx, y + ch / 2]] });
      y += ch + K.VG;
    }
    const restZones = concSingle ? M.zones.filter(z => z !== concZ) : M.zones;
    const quiet = restZones.filter(z => z.head && !z.units.length), act = restZones.filter(z => !quiet.includes(z));
    const nat = act.map(z => { const cm = amZoneMin(z, T), k = amCols(zw, cm, z.units.length); return { z, cm, k, w: wide ? Math.min(zw, amZoneW(k, cm * 1.12)) : zw }; });
    const rows = [[]]; let rw = 0;
    for (const n of nat) { if (rows[rows.length - 1].length && rw + n.w > zw) { rows.push([]); rw = 0; } rows[rows.length - 1].push(n); rw += n.w + K.ZG; }
    for (const row of rows) {
      if (!row.length) continue;
      const used = row.reduce((a, n) => a + n.w, 0) + (row.length - 1) * K.ZG, cols = row.reduce((a, n) => a + n.k * n.cm, 0), scale = wide ? Math.min(1.4, 1 + (zw - used) / Math.max(1, cols)) : 1;
      let x = zx, rowB = y; const by = y - 6;
      row.forEach((n, i) => {
        const w = wide ? Math.min(zw, n.w + n.k * n.cm * (scale - 1)) : zw, L = amLayZone(n.z, w, n.k, T, 'L'), z = n.z;
        if (i === 0) {
          const pre = z.head ? [[tx, hb], [tx, y + L.headMid], [zx + K.PAD, y + L.headMid]] : [[tx, hb], [tx, y + L.busY]];
          amPlace(out, z, x, y, L, z.head ? [] : pre);
          if (z.head) out.edges.push({ from: M.dir.id, to: z.head.id, pts: pre });
        } else {
          amPlace(out, z, x, y, L, z.head ? [] : [[tx, hb], [tx, by], [x - 7, by], [x - 7, y + L.busY]]);
          if (z.head) out.edges.push({ from: M.dir.id, to: z.head.id, pts: [[tx, hb], [tx, by], [x + K.PAD + 22, by], [x + K.PAD + 22, y + K.PAD]] });
        }
        rowB = Math.max(rowB, y + L.h); x += w + K.ZG;
      });
      y = rowB + K.VG;
    }
    if (quiet.length) { const per = Math.max(1, Math.min(quiet.length, Math.floor((zw + 8) / 178))); y = amQuietTiles(out, quiet, zx, y + 4, Math.min(zw, per * 248 - 8), per, T, [[tx, hb]], tx) + K.VG; }
    out.h = y - K.VG + SP; out.tpl = 'stack';
    return out;
  }
  function amFitLanes(active, T, avail, quietW, maxRows = 1) {
    const K = AMK, L = active.map(z => ({ z, cm: amZoneMin(z, T), k: Math.min(z.units.length, 4) }));
    const sum = () => L.reduce((a, l) => a + amZoneW(l.k, l.cm), 0) + (quietW ? quietW : 0) + Math.max(0, L.length - 1 + (quietW ? 1 : 0)) * K.ZG;
    for (;;) {
      if (sum() <= avail * maxRows - (maxRows > 1 ? 80 : 0)) break;
      const c = L.filter(l => l.k > 1).sort((a, b) => b.k - a.k)[0];
      if (!c) return maxRows > 1 ? L : null;
      c.k--;
    }
    return L;
  }
  // CROWN: Director in the middle of the top row (with OM Hermes service seat beside or under it), Analysts and Scouts as wings, repositories below
  function amCrown(M, W, d, touch) {
    const K = AMK, SP = 12, T = amTiers(d, touch, M.data.complete), out = amOut(W), avail = W - 2 * SP;
    const zk = k => M.zones.find(z => z.key === k && !(z.head && z.head.more)), an = zk('analysts'), sc = zk('scouts'), conc = zk('concierge');
    const topKeys = new Set(['analysts', 'scouts', 'concierge']);
    const extra = M.zones.filter(z => !z.head && !topKeys.has(z.key));
    const lanes = M.zones.filter(z => z.head), active = [...lanes.filter(z => z.units.length), ...extra], quiet = lanes.filter(z => !z.units.length);
    const quietW = quiet.length ? Math.max(216, Math.min(220, T.base)) : 0;
    const fit = amFitLanes(active, T, avail, quietW); if (!fit) return null;
    const hbBox = amHubBox(M, avail), hubW = hbBox.w, hubH = hbBox.h;
    const concSingle = conc && !conc.fold && conc.units.length === 1 && !conc.units[0].kids.length ? conc.units[0].node : null;
    const concTier = concSingle ? amTier(concSingle, T.head) : null;
    const concW = concSingle ? Math.max(180, amNeedW(concSingle, concTier)) : 0;
    const minWingNeed = Math.max(an ? amZoneMin(an, T) + 2 * K.PAD : 0, sc ? amZoneMin(sc, T) + 2 * K.PAD : 0);
    const pairW = concSingle ? hubW + 16 + concW : hubW;
    const concBeside = !!(concSingle && Math.round((W - pairW) / 2) - K.WG - SP >= minWingNeed);
    const centerW = concBeside ? pairW : hubW;
    const cx = Math.round(W / 2), hubX = concBeside ? Math.round((W - centerW) / 2) : cx - Math.round(hubW / 2);
    const wingAvailL = hubX - K.WG - SP, wingAvailR = W - SP - (hubX + centerW) - K.WG;
    let LA = null, LS = null, xA = 0, xS = 0;
    if (an) { const cm = amZoneMin(an, T); if (wingAvailL < cm + 2 * K.PAD) return null; const k = amCols(wingAvailL, cm, an.units.length); const cw = Math.min(cm * (W >= 1500 ? 1.5 : 1.25), (wingAvailL - 2 * K.PAD - (k - 1) * K.CG) / k); LA = amLayZone(an, amZoneW(k, cw), k, T, 'R'); xA = hubX - K.WG - LA.w; }
    if (sc) { const cm = amZoneMin(sc, T); if (wingAvailR < cm + 2 * K.PAD) return null; const k = amCols(wingAvailR, cm, sc.units.length); const cw = Math.min(cm * (W >= 1500 ? 1.5 : 1.25), (wingAvailR - 2 * K.PAD - (k - 1) * K.CG) / k); LS = amLayZone(sc, amZoneW(k, cw), k, T, 'L'); xS = hubX + centerW + K.WG; }
    const busLocal = K.PAD + K.LBL + 7, y0 = SP, hubY = Math.max(SP, Math.round(y0 + busLocal - hubH / 2)), hubMid = hubY + hubH / 2, hubB = hubY + hubH;
    out.hub = { x: hubX, y: hubY, w: hubW, h: hubH };
    let centerB = hubB;
    if (concBeside) {
      const chH = amNodeH(concSingle, concTier, concW), concX = hubX + hubW + 16, concY = hubY + Math.round((hubH - chH) / 2);
      out.items.push({ n: concSingle, x: concX, y: concY, w: concW, h: chH, tier: concTier, zone: 'concierge' });
      out.edges.push({ from: M.dir.id, to: concSingle.id, pts: [[hubX + hubW, hubMid], [concX, hubMid]] });
      centerB = Math.max(centerB, concY + chH);
    }
    if (LA) amPlace(out, an, xA, y0, LA, [[hubX, hubMid], [hubX - K.WG / 2, hubMid], [hubX - K.WG / 2, y0 + LA.busY]]);
    if (LS) {
      if (concBeside) {
        const sx = hubX + hubW + 8, routeY = centerB + 8;
        amPlace(out, sc, xS, y0, LS, [[hubX + hubW, hubMid], [sx, hubMid], [sx, routeY], [xS - K.WG / 2, routeY], [xS - K.WG / 2, y0 + LS.busY]]);
      } else {
        amPlace(out, sc, xS, y0, LS, [[hubX + hubW, hubMid], [xS - K.WG / 2, hubMid], [xS - K.WG / 2, y0 + LS.busY]]);
      }
    }
    const gx = hubX - K.WG / 2; let topB = Math.max(centerB, LA ? y0 + LA.h : 0, LS ? y0 + LS.h : 0), trunk;
    let serviceY = centerB + 16;
    const hasBelow = conc && !concBeside;
    if (hasBelow) {
      trunk = [[hubX + 18, hubB], [hubX + 18, centerB + 8], [gx, centerB + 8]];
      if (concSingle) {
        const chH = amNodeH(concSingle, concTier, hubW);
        out.items.push({ n: concSingle, x: hubX, y: serviceY, w: hubW, h: chH, tier: concTier, zone: 'concierge' });
        out.edges.push({ from: M.dir.id, to: concSingle.id, pts: [...trunk, [gx, serviceY + chH / 2], [hubX, serviceY + chH / 2]] });
        serviceY += chH + 12;
      } else {
        const LK = amLayZone(conc, hubW, 1, T, 'L');
        amPlace(out, conc, hubX, serviceY, LK, [...trunk, [gx, serviceY + LK.busY]]);
        serviceY += LK.h + 12;
      }
      topB = Math.max(topB, serviceY - 12);
    } else trunk = [[hubX + Math.round(hubW / 2), hubB]];
    const tX = hasBelow ? gx : hubX + Math.round(hubW / 2), busY = topB + 16, lanesY = busY + 10;
    trunk = [...trunk, [tX, busY]];
    const used = fit.reduce((a, l) => a + amZoneW(l.k, l.cm), 0) + quietW + Math.max(0, fit.length - 1 + (quietW ? 1 : 0)) * K.ZG;
    const colsTotal = fit.reduce((a, l) => a + l.k * l.cm, 0), scale = colsTotal ? Math.min(W >= 1500 ? 1.7 : 1.3, 1 + (avail - used) / colsTotal) : 1;
    const usedS = fit.reduce((a, l) => a + amZoneW(l.k, l.cm * scale), 0) + quietW + Math.max(0, fit.length - 1 + (quietW ? 1 : 0)) * K.ZG;
    let x = SP + Math.max(0, (avail - usedS) / 2), maxB = lanesY;
    for (const l of fit) {
      const w = amZoneW(l.k, l.cm * scale), L = amLayZone(l.z, w, l.k, T), px = x + K.PAD + 22;
      if (l.z.head) {
        amPlace(out, l.z, x, lanesY, L, []);
        out.edges.push({ from: M.dir.id, to: l.z.head.id, pts: [...trunk, [px, busY], [px, lanesY + K.PAD]] });
      } else {
        amPlace(out, l.z, x, lanesY, L, [...trunk, [x - 7, busY], [x - 7, lanesY + L.busY]]);
      }
      maxB = Math.max(maxB, lanesY + L.h); x += w + K.ZG;
    }
    if (quiet.length) maxB = Math.max(maxB, amQuietTiles(out, quiet, x + 14, lanesY + K.PAD, quietW - 14, 1, T, trunk, x + 5));
    out.h = maxB + SP; out.tpl = 'crown';
    return out;
  }
  // SPINE: wide and short. Advisors on the left, Director hub (with OM Hermes below it), then repositories flowing right in up to two rows
  function amSpine(M, W, d, touch) {
    const K = AMK, SP = 12, T = amTiers(d, touch, M.data.complete), out = amOut(W);
    const zk = k => M.zones.find(z => z.key === k && !(z.head && z.head.more));
    const topKeys = new Set(['analysts', 'scouts', 'concierge']);
    const extra = M.zones.filter(z => !z.head && !topKeys.has(z.key));
    const wing = [zk('analysts'), zk('scouts'), ...extra].filter(Boolean), conc = zk('concierge');
    const lanes = M.zones.filter(z => z.head), active = lanes.filter(z => z.units.length), quiet = lanes.filter(z => !z.units.length);
    const cmW = wing.length ? Math.max(...wing.map(z => amZoneMin(z, T))) : 0, wingMax = Math.max(cmW + 2 * K.PAD, W * 0.22);
    const kW = wing.length ? Math.min(2, amCols(wingMax, cmW, Math.max(...wing.map(z => z.units.length)))) : 0;
    const wingW = wing.length ? amZoneW(kW, Math.min(cmW * 1.5, (wingMax - 2 * K.PAD - (kW - 1) * K.CG) / kW)) : 0;
    const hbBox = amHubBox(M, W - 2 * SP), hubW = hbBox.w, hubH = hbBox.h;
    const hubX = SP + (wing.length ? wingW + K.WG : 0), busLocal = K.PAD + K.LBL + 7, hubY = Math.max(SP, Math.round(SP + busLocal - hubH / 2)), hubMid = hubY + hubH / 2, hubB = hubY + hubH, gx = hubX - K.WG / 2;
    out.hub = { x: hubX, y: hubY, w: hubW, h: hubH };
    let y = SP, leftB = hubB;
    wing.forEach((z, i) => { const L = amLayZone(z, wingW, Math.min(kW, Math.max(1, z.units.length)), T, 'R');
      amPlace(out, z, SP, y, L, [[hubX, hubMid], [gx, hubMid], [gx, y + L.busY]]); y += L.h + 10; leftB = Math.max(leftB, y - 10); });
    let midY = hubB + 16;
    const midEdge = targetY => wing.length ? [[hubX, hubMid], [gx, hubMid], [gx, targetY]] : [[hubX + 18, hubB], [hubX + 18, hubB + 8], [hubX - 10, hubB + 8], [hubX - 10, targetY]];
    if (conc) {
      const concSingle = !conc.fold && conc.units.length === 1 && !conc.units[0].kids.length ? conc.units[0].node : null;
      if (concSingle) {
        const concTier = amTier(concSingle, T.head), chH = amNodeH(concSingle, concTier, hubW);
        out.items.push({ n: concSingle, x: hubX, y: midY, w: hubW, h: chH, tier: concTier, zone: 'concierge' });
        out.edges.push({ from: M.dir.id, to: concSingle.id, pts: [...midEdge(midY + chH / 2), [hubX, midY + chH / 2]] });
        midY += chH + 12;
      } else {
        const LK = amLayZone(conc, hubW, 1, T, 'L');
        amPlace(out, conc, hubX, midY, LK, midEdge(midY + LK.busY));
        midY += LK.h + 12;
      }
      leftB = Math.max(leftB, midY - 12);
    }
    const x0 = hubX + hubW + K.WG, availL = W - SP - x0; if (availL < 300) return null;
    const quietW = quiet.length ? Math.max(216, Math.min(220, T.base)) : 0;
    const fit = amFitLanes(active, T, availL, quietW, 2);
    // shelf-pack lanes into rows
    const rows = [[]]; let rw = 0;
    for (const l of fit) { const w = amZoneW(l.k, l.cm); if (rw + w > availL && rows[rows.length - 1].length) { rows.push([]); rw = 0; } if (w > availL) return null; rows[rows.length - 1].push(l); rw += w + K.ZG; }
    let quietRow = rows.length - 1; if (quietW && rw + quietW > availL) { rows.push([]); quietRow = rows.length - 1; }
    if (rows.length > 2) return null;
    const tvx = x0 - 12; let rowY = hubMid + 12, maxB = hubB;
    rows.forEach((row, r) => {
      const hasQ = quietW && r === quietRow, used = row.reduce((a, l) => a + amZoneW(l.k, l.cm), 0) + (hasQ ? quietW : 0) + Math.max(0, row.length - 1 + (hasQ ? 1 : 0)) * K.ZG;
      const colsTotal = row.reduce((a, l) => a + l.k * l.cm, 0), scale = colsTotal ? Math.min(1.7, 1 + (availL - used) / colsTotal) : 1;
      const busY = r === 0 ? hubMid : rowY - 10, trunk = r === 0 ? [[hubX + hubW, hubMid]] : [[hubX + hubW, hubMid], [tvx, hubMid], [tvx, busY]];
      let x = x0, rowB = rowY;
      for (const l of row) { const w = amZoneW(l.k, l.cm * scale), L = amLayZone(l.z, w, l.k, T), px = x + K.PAD + 22;
        amPlace(out, l.z, x, rowY, L, []); out.edges.push({ from: M.dir.id, to: l.z.head.id, pts: [...trunk, [px, busY], [px, rowY + K.PAD]] }); rowB = Math.max(rowB, rowY + L.h); x += w + K.ZG; }
      if (hasQ) rowB = Math.max(rowB, amQuietTiles(out, quiet, x + 14, rowY + K.PAD, quietW - 14, 1, T, [...trunk, [x + 5, busY]], x + 5));
      maxB = Math.max(maxB, rowB); rowY = rowB + 26;
    });
    out.h = Math.max(maxB, leftB) + SP; out.tpl = 'spine';
    return out;
  }
  const amPolyLen = pts => pts.reduce((a, p, i) => i ? a + Math.abs(p[0] - pts[i - 1][0]) + Math.abs(p[1] - pts[i - 1][1]) : 0, 0);
  function amScore(o, W, Hb, d) {
    const xs = o.items.map(i => i.x + i.w).concat(o.regions.map(r => r.x + r.w), [o.hub.x + o.hub.w]);
    o.cw = Math.max(...xs);
    if (o.cw > W + 0.5) return Infinity;
    // v3.1 (A2): the share of the canvas width the map spans; empty width is punished on its own, not only empty area
    o.x0 = Math.min(o.hub.x, ...o.items.map(i => i.x), ...o.regions.map(r => r.x)); o.used = (o.cw - o.x0) / W;
    const area = o.items.reduce((a, i) => a + Math.min(i.w, amNeedW(i.n, i.tier) * 1.5 + 60) * i.h, 0) + Math.min(o.hub.w, AMK.HUBW) * o.hub.h;
    const white = 1 - area / (W * Math.max(o.h, 1)), over = Math.max(0, o.h - Hb) / Hb;
    const edge = o.edges.reduce((a, e) => a + amPolyLen(e.pts), 0) / (Math.max(1, o.edges.length) * (W + o.h) / 2);
    return 4 * over + white + 1.2 * (1 - o.used) + 0.6 * edge - 0.14 * Math.min(d, 2) - (d === 3 ? 0.04 : 0);
  }
  // v3.1.1 (C28 · D76): the side rail is gone, so on a large screen a small fleet fills the width with wider cards. The finished
  // composition is stretched sideways (boxes, gaps and lines alike, on whole pixels), by at most 2.2 times, and scored again.
  function amStretch(o, W) {
    const SP = 12, f = Math.min(2.2, (W - 2 * SP) / (o.cw - o.x0)); if (!(f > 1.02)) return;
    const x0 = o.x0, sx = x => Math.round(SP + (x - x0) * f), box = b => { const l = sx(b.x), r = sx(b.x + b.w); b.x = l; b.w = r - l; };
    o.hub = { ...o.hub }; box(o.hub); o.items.forEach(box); o.regions.forEach(box); o.labels.forEach(box);
    for (const e of o.edges) e.pts = e.pts.map(([x, y]) => [sx(x), y]);
    o.stretch = +f.toFixed(3);
  }
  function amLayout(M, W, Hb, opt = {}) {
    const touch = !!opt.touch, cands = [];
    const tpls = W < 700 ? [amStack] : W < 1500 ? [amCrown, amStack] : [amSpine, amCrown];
    const ds = opt.detail != null ? [opt.detail] : opt.rich ? [3, 2, 1, 0] : [2, 1, 0];
    for (const f of tpls) for (const d of ds) { const o = f(M, W, d, touch); if (!o) continue; o.d = d; let sc = amScore(o, W, Hb, d); if (opt.rich && sc < Infinity && o.used < 0.9) { amStretch(o, W); sc = amScore(o, W, Hb, d); } o.score = sc - (opt.prefer === o.tpl + d ? 0.15 : 0); if (o.score < Infinity) cands.push(o); }
    if (!cands.length) { const o = amStack(M, W, 0, touch); o.d = 0; o.score = amScore(o, W, Hb, 0); return o; }
    // D58: a composition that fits the screen height beats one that does not, whatever its score
    const best = cands.sort((a, b) => (a.h > Hb) - (b.h > Hb) || a.score - b.score)[0];
    if (best.h > Hb && W < 700 && AMK === AMK_STD) {
      AMK = AMK_TIGHT;
      try { const t = amLayout(M, W, Hb, opt); t.tight = true; if (t.h < best.h) return t; } finally { AMK = AMK_STD; }
    }
    return best;
  }
  // v3.2.14 (#963 c1): count real visible agent rows (Director hub + every non-more drawn node)
  const amVisCount = L => L.items.filter(it => !it.n.more).length + 1;
  // D58: the map fits one screen. The width and the detail level are tried first (amLayout); what is still too tall folds,
  // quietest first: whole repositories with nothing that needs j3w1, then the teams under a coordinator or an analyst.
  // On a phone one more step: a zone keeps only the agents that need j3w1 and folds the rest into one tile.
  // Never folded: an agent waiting on j3w1 or failed, the open agent's line of command, anything j3w1 unfolded by hand.
  // v3.2.14 (#963 c1): a higher detail level never shows fewer visible agents than the level below it (More >= Auto >= Less).
  // At More (or any detail > 0) amAuto computes the lower level's folded set first and may fold only what that level folded;
  // if the taller cards still exceed Hb, the map grows past the screen and scrolls (log below it).
  function amAuto(data, W, Hb, opt = {}) {
    const collapsed = new Set(data.complete ? [] : opt.collapsed || []), keep = new Set(opt.expanded || []), partial = new Set();
    const sel = opt.sel ? new Set([opt.sel, ...amAncestors(amModel(data), opt.sel)]) : new Set();
    let M = amModel(data, collapsed, partial, sel, keep), L = amLayout(M, W, Hb, opt);
    if (data.complete || opt.noAuto || L.h <= Hb) {
      const res = { M, L, collapsed: new Set([...collapsed, ...partial]) };
      Object.defineProperties(res, { _col: { value: collapsed }, _par: { value: partial } });
      return res;
    }
    let allowCol = null, allowPar = null, minVis = 0;
    if (opt.detail != null && opt.detail > 0) {
      const base = amAuto(data, W, Hb, { ...opt, detail: opt.detail > 1 ? null : 0 });
      allowCol = base._col || base.collapsed;
      allowPar = base._par || base.collapsed;
      minVis = amVisCount(base.L);
    } else if (opt.detail == null && !opt._noFloor) {
      const less = amAuto(data, W, Hb, { ...opt, detail: 0, _noFloor: true });
      allowCol = less._col || less.collapsed;
      allowPar = less._par || less.collapsed;
      minVis = amVisCount(less.L);
    }
    const prio = s => (s.working || 0) + (s.review || 0), order = [];
    for (let i = 0; i < 80 && L.h > Hb; i++) {
      const lane = M.zones.filter(z => z.head && z.units.length && !partial.has(z.key) && !keep.has(z.head.id) && !sel.has(z.head.id) && !amAtt(z.head) && (!allowCol || allowCol.has(z.head.id))).sort((a, b) => prio(a.sum) - prio(b.sum) || b.sum.n - a.sum.n)[0];
      if (lane) { collapsed.add(lane.head.id); order.push([collapsed, lane.head.id]); }
      else {
        const team = M.zones.flatMap(z => z.units).filter(u => u.kids.length && !keep.has(u.node.id) && !sel.has(u.node.id) && !u.kids.some(amAtt) && (!allowCol || allowCol.has(u.node.id))).sort((a, b) => prio(a.sum) - prio(b.sum) || b.sum.n - a.sum.n)[0];
        if (team) { collapsed.add(team.node.id); order.push([collapsed, team.node.id]); }
        else {
          const loose = z => z.units.some(u => (!amAtt(u.node) && !sel.has(u.node.id)) || (!keep.has(u.node.id) && u.kids.some(k => !amAtt(k) && !sel.has(k.id))));
          const z = M.zones.filter(z => z.units.length && !partial.has(z.key) && !keep.has(z.head ? z.head.id : 'more:' + z.key) && loose(z) && (!allowPar || allowPar.has(z.key))).sort((a, b) => b.sum.n - a.sum.n)[0];
          if (!z) break;
          partial.add(z.key); order.push([partial, z.key]);
        }
      }
      const Mnext = amModel(data, collapsed, partial, sel, keep), Lnext = amLayout(Mnext, W, Hb, opt);
      if (minVis && amVisCount(Lnext) < minVis) {
        const [set, id] = order.pop(); set.delete(id);
        break;
      }
      M = Mnext; L = Lnext;
    }
    // the last fold may free more room than was needed: open again, busiest first, whatever still fits the screen
    if (L.h <= Hb) for (const [set, id] of order.slice(0, -1).reverse()) {
      set.delete(id);
      const M2 = amModel(data, collapsed, partial, sel, keep), L2 = amLayout(M2, W, Hb, opt);
      if (L2.h <= Hb) { M = M2; L = L2; } else set.add(id);
    }
    const res = { M, L, collapsed: new Set([...collapsed, ...partial]) };
    Object.defineProperties(res, { _col: { value: collapsed }, _par: { value: partial } });
    return res;
  }

  /* ==========================================================================
     AGENT MAP · RENDER + INTERACTION
     ========================================================================== */
  const amRcls = n => 'r-' + (AM_RCLS[n.role] || 'worker');
  const amGlyph = n => (AM_ROLES[n.role] || ['', '▪'])[1];
  const amCounts = (s, words = true) => ['you', 'failed', 'working', 'review', 'finished'].filter(k => s[k]).map(k => `<span class="${{ you: 'y', failed: 'f', working: 'w', review: 'r', finished: 'k' }[k]}">${amSg(k)}${esc(s[k])}${words ? ' ' + esc(AM_STATES[k]) : ''}</span>`).join('');
  function amPath(pts, cut = 4) {
    const p = pts.filter((q, i) => !i || Math.abs(q[0] - pts[i - 1][0]) + Math.abs(q[1] - pts[i - 1][1]) > 0.5);
    if (p.length < 2) return '';
    let d = `M${p[0][0].toFixed(1)} ${p[0][1].toFixed(1)}`;
    for (let i = 1; i < p.length - 1; i++) {
      const [ax, ay] = p[i - 1], [bx, by] = p[i], [cx, cy] = p[i + 1];
      const l1 = Math.hypot(bx - ax, by - ay), l2 = Math.hypot(cx - bx, cy - by), c = Math.min(cut, l1 / 2, l2 / 2);
      d += `L${(bx - (bx - ax) / l1 * c).toFixed(1)} ${(by - (by - ay) / l1 * c).toFixed(1)}L${(bx + (cx - bx) / l2 * c).toFixed(1)} ${(by + (cy - by) / l2 * c).toFixed(1)}`;
    }
    const e = p[p.length - 1];
    return d + `L${e[0].toFixed(1)} ${e[1].toFixed(1)}`;
  }
  function amNodeInner(it, M) {
    if (it.n.more) return `<span class="r1"><span class="g" aria-hidden="true">${rm(it.n.glyph)}</span><span class="ct">${esc(it.n.title)}</span></span><span class="r2"><span class="fold">▸ ${esc(it.hidden)} folded</span>${amCounts(it.sum, false)}</span>`;
    const n = it.n, g = `<span class="g" aria-hidden="true">${rm(amGlyph(n))}</span>`, word = amWord(n), when = n.st === 'unknown' && n.since ? `${amTimeWord(n)} ${n.since}` : n.since;
    const title = `<span class="ct">${n.role === 'coordinator' && n.issue ? `<span class="is">${esc(n.issue)}</span> ` : ''}${esc(n.title)}</span>`;
    const sm = `<span class="sm" aria-hidden="true">${sgPlain(AM_SGK[n.st] || 'neutral')}</span>`;
    if (it.tier === 'chip') { it.route = 'tip'; return `<span class="r1">${g}${title}${sm}</span>`; }
    const stw = `<span class="stw">${amSg(n.st)}${esc(word)}</span>`;
    const fold = it.hidden ? `<span class="fold">▸ ${esc(it.hidden)} folded</span>` : '';
    const cnt = it.sum && it.sum.n ? `<span>${esc(it.sum.n)} ${it.sum.n === 1 ? 'agent' : 'agents'}</span>${amCounts(it.sum, it.w > 330)}` : '';
    // v3.2 · B: model · effort on every node that has a second row. A card has its own route row. A line writes the route in its
    // detail row when it fits, the model alone when only that fits; a chip has one row, so its route is in the tooltip and the drawer.
    // The row drops what does not fit from the right, whole items only: state, marks, route, then the time.
    const wide = it.w > 300, CW = AM_CH, glyphW = 13.2 + 4, avail = it.w - 20;
    const marksW = (n.health ? glyphW + (wide ? AM_HEALTH[n.health][2].length * CW : 0) + 8 : 0) + (n.silent ? glyphW + ((wide ? 7 : 0) + String(n.silent).length + 1) * CW + 8 : 0) + (n.fb && it.tier !== 'card' ? glyphW + (wide ? 8 * CW : 0) + 8 : 0);
    const stateW = glyphW + word.length * CW, foldW = it.hidden ? (String(it.hidden).length + 10) * CW + 8 : 0, left = avail - stateW - marksW - foldW - 8;
    const routeTxt = it.tier !== 'line' || it.head ? '' : amRouteText(n).length * CW <= left ? amRouteText(n) : n.model.length * CW <= left ? n.model : '';
    it.route = it.tier === 'card' ? 'row' : routeTxt === amRouteText(n) && routeTxt ? 'full' : routeTxt ? 'model' : 'tip';
    let used2 = stateW + marksW + foldW + (routeTxt ? routeTxt.length * CW + 8 : 0);
    const whenHtml = when && used2 + 8 + when.length * CW <= avail ? (used2 += 8 + when.length * CW, `<span>${esc(when)}</span>`) : '';
    let cntHtml = '';
    if (it.sum && it.sum.n && (it.head || !M.data.complete && it.tier !== 'line')) {
      const cntLbl = `${it.sum.n} ${M.data.complete ? (it.sum.n === 1 ? 'card' : 'cards') : (it.sum.n === 1 ? 'agent' : 'agents')}`, cntW = cntLbl.length * CW;
      if (used2 + 8 + cntW <= avail) {
        used2 += 8 + cntW; cntHtml = `<span>${esc(cntLbl)}</span>`;
        const cWords = it.w > 330, ks = ['you', 'failed', 'working', 'review', 'finished'].filter(k => it.sum[k]);
        for (const k of ks) {
          const kw = glyphW + String(it.sum[k]).length * CW + (cWords ? (AM_STATES[k].length + 1) * CW : 0);
          if (used2 + 8 + kw <= avail) { used2 += 8 + kw; cntHtml += `<span class="${{ you: 'y', failed: 'f', working: 'w', review: 'r', finished: 'k' }[k]}">${amSg(k)}${esc(it.sum[k])}${cWords ? ' ' + esc(AM_STATES[k]) : ''}</span>`; }
        }
      }
    }
    it.r2w = 11 + used2 + 12;
    const r2 = `<span class="r2">${stw}${amHealth(n, wide)}${amSilent(n, wide)}${it.tier === 'card' ? '' : amFallback(n, wide)}${it.hidden ? fold : ''}${routeTxt ? `<span class="rte" data-route="${it.route}">${esc(routeTxt)}</span>` : ''}${whenHtml}${cntHtml}</span>`;
    const r3 = it.tier === 'card' ? amRouteRow(n, M.data.complete) : '';
    return `<span class="r1">${g}${title}</span>${r2}${r3}`;
  }
  function amRouteRow(n, complete) {
    const route = complete ? [n.model, n.effort].filter(Boolean).join(' · ') || 'not recorded' : `${n.model} · ${n.effort}`;
    return `<span class="r3"><span class="rt" data-identity="${esc(n.prov)}" data-route="row"><svg viewBox="0 0 16 16" aria-hidden="true">${Object.hasOwn(PROV_PATH, n.prov) ? PROV_PATH[n.prov] : ''}</svg>${esc(route)}</span>${amFallback(n, true)}</span>`;
  }
  const amLabelHtml = (l, w = 999) => {
    const z = l.z, cnt = ['you', 'failed', 'working', 'review', 'finished'].filter(k => z.sum[k]);
    const need = c => (z.name.length * 1.12 + 3 + String(z.sum.n).length) * AM_CH * 0.92 + 16 + (c ? cnt.length * 34 : 0);
    return `<span class="g" aria-hidden="true">${rm(z.glyph)}</span><b>${esc(z.name)}</b><span>${esc(z.sum.n)}</span>${need(true) <= w ? amCounts(z.sum, false) : ''}`;
  };
  const amTip = (n, M) => { if (n.more) return `${n.title}: agents folded here`; const p = M.parent.get(n.id), pn = p && M.byId.get(p); return `${n.title} · ${AM_ROLES[n.role][0]} · ${amWord(n)} ${amTimeWord(n)} ${n.since}${amRouteText(n) ? ` · ${amRouteText(n)}` : ''}${n.silent ? ` · silent ${n.silent}m` : ''}${n.fb ? ` · fallback, asked for ${n.req.model}` : ''}${n.health ? ` · ${AM_HEALTH[n.health][1]}` : ''}${n.parentNotRecorded || n.orphan ? ' · reports to not recorded' : pn ? ` · reports to ${pn.title}` : ''}`; };

  class AgentMap {
    constructor(root, cfg) {
      this.root = root; this.cfg = cfg; this.data = structuredClone(cfg.data);
      this.sel = cfg.sel || null; this.modelFilter = cfg.modelFilter || null; this.collapsed = new Set(); this.expanded = new Set(); this.detail = cfg.detail ?? null; this.els = new Map(); this.regEls = new Map(); this.lblEls = new Map();
      setMarkup(root, `<div class="am3-bar"><div class="am3-sum" data-am-sum></div><div class="am3-tools"><span class="lay" data-am-lay></span><span class="seg sm" role="radiogroup" aria-label="Detail"><button type="button" role="radio" aria-checked="true" data-am-detail="auto">Auto</button><button type="button" role="radio" aria-checked="false" data-am-detail="0">Less</button><button type="button" role="radio" aria-checked="false" data-am-detail="2">More</button></span></div></div>
        <div class="am3-stage"><div class="am3-canvas" role="group" aria-label="Agent map"><svg class="am3-edges" aria-hidden="true"></svg><svg class="am3-sig" aria-hidden="true"></svg></div></div>`);
      this.canvas = root.querySelector('.am3-canvas'); this.svg = root.querySelector('.am3-edges'); this.sig = root.querySelector('.am3-sig');
      root.addEventListener('click', e => this.onClick(e));
      root.addEventListener('mouseover', e => this.onHover(e.target.closest('.am3-n')));
      root.addEventListener('mouseleave', () => this.onHover(null));
      root.addEventListener('focusin', e => this.onHover(e.target.closest('.am3-n')));
      root.addEventListener('keydown', e => { if (e.key === 'Escape' && (this.sel || this.modelFilter)) { this.sel = null; this.modelFilter = null; this.layout(); this.cfg.onSelect?.(null, this); this.cfg.onModelFilter?.(null, this); } });
      this.layout(true);
      for (const s of cfg.signals || []) this.freeze(s);
    }
    writeSum() {
      if (this.data.complete) {
        const all = [...amModel(this.data).byId.values()];
        const counts = {};
        for (const n of all) counts[n.st] = (counts[n.st] || 0) + 1;
        const silent = all.filter(n => n.silent).length;
        setMarkup(this.root.querySelector('[data-am-sum]'), `<b>${all.length} cards</b>${amCounts(counts)}${silent ? `<span class="y" data-am-silent>${sgPlain('silent', 'is-ch')} ${silent} silent</span>` : ''}`);
        return;
      }
      const M = amModel(this.data), all = [...M.byId.values()].filter(n => !n.more && n.role !== 'director'), cnt = k => all.filter(n => n.st === k).length;
      setMarkup(this.root.querySelector('[data-am-sum]'), `<b>${all.length} agents</b><span>+ Director</span>${cnt('you') ? `<span class="y">${amSg('you')} ${cnt('you')} waiting on ${esc(ownerName())}</span>` : ''}${cnt('failed') ? `<span class="f">${amSg('failed')} ${cnt('failed')} failed</span>` : ''}${all.filter(n => n.silent).length ? `<span class="y" data-am-silent>${sgPlain('silent', 'is-ch')} ${all.filter(n => n.silent).length} silent</span>` : ''}`);
    }
    layout(first = false) {
      const c = this.cfg, stageEl = this.root.querySelector('.am3-stage'), main = this.root.parentElement, vpW0 = this.root.closest('.vp')?.offsetWidth || 0;
      // v3.1 (A2): a large screen uses its width: the type may step up (12 → 14 px, → 16 px on ultrawide) and leaves may be cards.
      // v3.1.1 (C28, D76): the side rail is retired; the map keeps the whole width and the session log sits just below it.
      // Each combination is laid out and scored; a combination that would fold more repositories than the plain one is not considered.
      const big = vpW0 >= 1900 && main.classList.contains('am-main');
      const W0 = Math.floor(stageEl.clientWidth);
      if (!W0) return;
      // D58: the height the map may use is the screen minus the page chrome and this bar as it really measures
      this.writeSum();
      const hb = c.H ? Math.max(260, c.H - c.chrome - this.root.querySelector('.am3-bar').offsetHeight - (W0 < 700 ? 8 : 20)) : c.hb;
      this.hb = hb;
      const zooms = vpW0 >= 3000 ? [1, 7 / 6, 4 / 3] : vpW0 >= 2200 ? [1, 7 / 6] : [1];
      const run = budget => { const cands = zooms.map(z => { const r = amAuto(this.data, Math.floor(W0 / z), budget / z, { touch: c.touch, sel: this.sel, collapsed: this.collapsed, expanded: this.expanded, detail: this.detail, prefer: this.prefer, rich: big });
          const key = z.toFixed(3); return { ...r, z, key, score: r.L.score - (this.frameKey === key ? 0.15 : 0) }; });
        const maxVis = Math.max(...cands.map(k => amVisCount(k.L))), visCands = cands.filter(k => amVisCount(k.L) === maxVis);
        const minFold = Math.min(...visCands.map(k => k.collapsed.size));
        return visCands.filter(k => k.collapsed.size === minFold).sort((a, b) => (a.L.h * a.z > budget) - (b.L.h * b.z > budget) || a.score - b.score)[0]; };
      // C28 (D76): the log's heading and newest row count as part of the first screen. The map gives them room when it can do so
      // without folding more than it must for the screen alone; where it cannot, the map keeps the screen and the log starts below it.
      const logEl = c.H ? main.querySelector?.('[data-am-log]') : null;
      const peek = logEl ? 12 + (logEl.querySelector('.panel-hd')?.offsetHeight || 0) + (logEl.querySelector('.am-log-row, .empty')?.offsetHeight || 0) + 2 : 0;
      let pick = run(hb), peekShown = !!peek && pick.L.h * pick.z <= hb - peek + 0.5;
      if (peek && !peekShown && hb - peek >= 260) { const p2 = run(hb - peek); /* never at the price of an agent: the same groups stay open and as many nodes are drawn; only the detail level or the composition may change */
        if (p2.L.h * p2.z <= hb - peek + 0.5 && p2.collapsed.size <= pick.collapsed.size && [...p2.collapsed].every(k => pick.collapsed.has(k)) && p2.L.items.length >= pick.L.items.length) { pick = p2; peekShown = true; } }
      this.peek = peek; this.peekShown = peekShown; this.root.dataset.logPeek = peek ? (peekShown ? 'shown' : 'below') : '';
      const { M, L, collapsed } = pick;
      this.frameKey = pick.key; this.zoom = pick.z;
      this.M = M; this.L = L; this.full = null; this.auto = collapsed; this.prefer = L.tpl + L.d;
      const cv = this.canvas; cv.style.zoom = pick.z === 1 ? '' : pick.z.toFixed(4);
      this.root.dataset.zoom = pick.z.toFixed(3); this.root.dataset.used = (L.used ?? 0).toFixed(3); cv.style.width = L.W + 'px'; cv.style.height = Math.ceil(L.h) + 'px';
      this.svg.setAttribute('width', L.W); this.svg.setAttribute('height', Math.ceil(L.h)); this.sig.setAttribute('width', L.W); this.sig.setAttribute('height', Math.ceil(L.h));
      // regions + labels
      const sync = (map, list, cls, fill) => { const seen = new Set(); for (const r of list) { seen.add(r.key); let el = map.get(r.key); if (!el) { el = document.createElement('div'); el.className = cls; cv.prepend(el); map.set(r.key, el); } fill(el, r); } for (const [k, el] of map) if (!seen.has(k)) { el.remove(); map.delete(k); } };
      sync(this.regEls, L.regions, 'am3-reg', (el, r) => { el.style.cssText = `transform:translate(${r.x}px,${r.y}px);width:${r.w}px;height:${r.h}px`; });
      sync(this.lblEls, L.labels, 'am3-rl', (el, l) => { el.className = `am3-rl ${l.z.rcls}`; el.dataset.zone = l.key; el.style.transform = `translate(${l.x}px,${l.y}px)`; setMarkup(el, amLabelHtml(l, l.w)); });
      // nodes
      const items = [{ n: M.dir, ...L.hub, hub: true }, ...L.items], seen = new Set(), hits = amHitAreas(items, pick.z, L.W, Math.ceil(L.h)), hp = v => `${Math.max(0, v).toFixed(2)}px`;
      let rel = this.sel ? new Set([this.sel, ...amAncestors(M, this.sel), ...amDesc(M, this.sel)]) : null;
      if (!rel && this.modelFilter) {
        const mf = this.modelFilter, F = this.full ||= amModel(this.data);
        rel = new Set();
        for (const it of items) {
          const n = it.n;
          if (n.model === mf) rel.add(n.id);
          else if (it.hidden || n.more) {
            for (const x of F.byId.values()) if (x.model === mf && this.visId(x.id, M, F) === n.id) { rel.add(n.id); break; }
          }
        }
      }
      for (const it of items) {
        const n = it.n; seen.add(n.id); let el = this.els.get(n.id);
        if (!el) { el = document.createElement('a'); el.href = `#/agents/${n.id}`; el.dataset.id = n.id; cv.append(el); this.els.set(n.id, el); if (!first) el.classList.add('is-new'); }
        const lane = n.ln != null ? ` lane ln${n.ln}` : '';
        el.className = `am3-n ${n.more ? 'is-more ' + n.rcls : amRcls(n)} s-${n.st}${lane}${it.hub ? ' hub' : ` t-${it.tier}`}${it.head ? ' is-head' : ''}${it.tile ? ' is-tile' : ''}${this.sel === n.id ? ' is-sel' : ''}${rel?.has(n.id) ? ' is-rel' : ''}${el.classList.contains('is-new') ? ' is-new' : ''}`;
        const hx = hits[items.indexOf(it)];
        el.style.cssText = `transform:translate(${it.x.toFixed(1)}px,${it.y.toFixed(1)}px);width:${it.w.toFixed(1)}px;height:${it.h.toFixed(1)}px;--hit-t:${hp(hx.t)};--hit-r:${hp(hx.r)};--hit-b:${hp(hx.b)};--hit-l:${hp(hx.l)}`;
        el.setAttribute('aria-label', amTip(n, M) + (it.hidden ? `. ${it.hidden} agents folded, activate to unfold` : ''));
        if (this.sel === n.id) el.setAttribute('aria-current', 'true'); else el.removeAttribute('aria-current');
        el.dataset.parent = M.parent.get(n.id) || '';
        if (n.model) el.dataset.model = n.model; else delete el.dataset.model;
        el.dataset.tip = amTip(n, M);
        if (it.hidden || (it.head && (n.kids || []).length)) el.dataset.fold = it.hidden ? 'closed' : 'open'; else delete el.dataset.fold;
        const hubCount = amCountOthers(M);
        const hubWhen = n.st === 'unknown' && n.since ? `${amTimeWord(n)} ${n.since}` : (n.since || '');
        const hubR3 = n.model || M.data.complete ? amRouteRow(n, M.data.complete) : '';
        setMarkup(el, it.hub
          ? `<span class="em" aria-hidden="true">${rm('★')}</span><span class="hc"><span class="hn">DIRECTOR</span><span class="hs"><span class="stw">${amSg(n.st)}${esc(amWord(n))}</span>${amHealth(n, it.w > 300)}${amSilent(n, it.w > 300)}${hubWhen ? `<span>${esc(hubWhen)}</span>` : ''}<span>${hubCount} ${M.data.complete ? 'other cards' : 'agents'}</span></span>${hubR3}</span>`
          : amNodeInner(it, M));
        { const h = document.createElement('i'); h.className = 'am3-hit'; h.setAttribute('aria-hidden', 'true'); el.append(h); }   // v3.2.5: the touch hit area
      }
      for (const [id, el] of this.els) if (!seen.has(id)) { el.remove(); this.els.delete(id); }
      this.root.classList.toggle('has-focus', !!(this.sel || this.modelFilter));
      if (this.modelFilter) this.root.dataset.modelFilter = this.modelFilter; else delete this.root.dataset.modelFilter;
      // edges
      this.edges = new Map(L.edges.map(e => [e.to, e]));
      setMarkup(this.svg, L.edges.map(e => { const t = M.byId.get(e.to), hi = rel && rel.has(e.to) && rel.has(e.from);
        return `<path d="${amPath(e.pts)}" data-from="${esc(e.from)}" data-to="${esc(e.to)}" class="${e.from === 'director' ? 'l1' : ''}${e.lane != null ? ` ln ln${+e.lane}` : ''} s-${esc(t.st)}${hi ? ' hi' : ''}"/>`; }).join(''));
      const dn = ['compact', 'standard', 'full', 'rich'][L.d];
      this.root.querySelector('[data-am-lay]').textContent = (W0 < 600 ? `${L.tpl} · ${dn}` : `${L.tpl} layout · ${dn} detail`) + `${pick.z > 1 ? ` · ${Math.round(12 * pick.z)} px type` : ''}${this.auto.size ? ` · ${this.auto.size} folded` : ''}`;
      this.root.dataset.folded = this.auto.size; this.root.dataset.mapH = Math.ceil(L.h * pick.z); this.root.dataset.screenH = hb; if (L.tight) this.root.dataset.tight = ''; else delete this.root.dataset.tight;
      this.root.dataset.tpl = L.tpl; this.root.dataset.detailLevel = L.d;
      for (const b of this.root.querySelectorAll('[data-am-detail]')) b.setAttribute('aria-checked', String((this.detail == null ? 'auto' : String(this.detail)) === b.dataset.amDetail));
      { const tv = this.root.closest('.vp[data-touch]'); if (tv) requestAnimationFrame(() => tv._hitCells ? tv._hitCells() : hitCells(tv)); }   // v3.2.5 (item 6): the touch areas follow the new layout
      this.keepMotion();   // v3.2.5 (item 10, #788): what is moving and still on the map carries on; until v3.2.4 every redraw cleared it
      // narrow + agent open: the map becomes a pannable window above the detail sheet, scrolled to the agent
      const stage = stageEl, vpW = vpW0 || L.W, pan = !!this.sel && vpW < 900 && c.H;
      if (pan) {
        const sheetH = Math.round(c.H * 0.46), viewH = Math.max(176, c.H - c.chrome - this.root.querySelector('.am3-bar').offsetHeight - sheetH), it = items.find(i => i.n.id === this.sel);
        this.root.parentElement.style.setProperty('--sheet-h', sheetH + 'px');
        stage.style.height = Math.min(viewH, Math.ceil(L.h)) + 'px'; stage.classList.add('is-pan', 't-scroll'); stage.tabIndex = 0; stage.setAttribute('role', 'region'); stage.setAttribute('aria-label', 'Agent map, scrolls');
        if (typeof scrollMount === 'function') scrollMount(stage);
        if (it) stage.scrollTop = Math.max(0, it.y + it.h / 2 - viewH / 2);
      } else if (stage.classList.contains('is-pan')) { stage.style.height = ''; stage.classList.remove('is-pan', 't-scroll'); stage.removeAttribute('tabindex'); stage.removeAttribute('role'); stage.removeAttribute('aria-label'); }
    }
    onClick(e) {
      const db = e.target.closest('[data-am-detail]');
      if (db) { this.detail = db.dataset.amDetail === 'auto' ? null : +db.dataset.amDetail; this.prefer = null; this.layout(); return; }
      const el = e.target.closest('.am3-n'); if (!el) return;
      e.preventDefault();
      const id = el.dataset.id;
      if (el.dataset.fold === 'closed') { this.collapsed.delete(id); this.expanded.add(id); }
      if (id.startsWith('more:')) { this.layout(); return; }
      this.sel = this.sel === id ? null : id;
      if (this.sel && this.modelFilter) { this.modelFilter = null; this.cfg.onModelFilter?.(null, this); }
      this.layout(); this.cfg.onSelect?.(this.sel, this);
    }
    visId(id, M, F) { const fold = M && M.foldOf; while (id && !M.byId.has(id)) { const t = fold && fold.get(id); id = t && M.byId.has(t) ? t : F.parent.get(id); } return id || null; }
    setModelFilter(model) {
      this.modelFilter = this.modelFilter === model ? null : (model || null);
      if (this.modelFilter && this.sel) { this.sel = null; this.cfg.onSelect?.(null, this); }
      this.layout(); this.cfg.onModelFilter?.(this.modelFilter, this);
    }
    onHover(el) {
      for (const p of this.svg.querySelectorAll('path.hov')) p.classList.remove('hov', 'hi');
      if (!el || this.sel) return;
      const id = el.dataset.id, chain = new Set([id, ...amAncestors(this.M, id)]);
      for (const p of this.svg.querySelectorAll('path')) if (chain.has(p.dataset.to)) p.classList.add('hov', 'hi');
    }
    // the real route between two agents: up the sender's parent edges and down to the receiver
    // an agent inside a folded repository is represented by the nearest ancestor that is drawn
    vis(id) { const F = this.full ||= amModel(this.data), fold = this.M && this.M.foldOf; while (id && !this.els.has(id)) { const t = fold && fold.get(id); id = t && this.els.has(t) ? t : F.parent.get(id); } return id || null; }
    route(from, to) {
      const up = [from, ...amAncestors(this.M, from)], down = [to, ...amAncestors(this.M, to)];
      const meet = up.find(x => down.includes(x)); if (!meet) return null;
      let pts = [];
      for (const id of up.slice(0, up.indexOf(meet))) { const e = this.edges.get(id); if (!e) return null; pts = pts.concat([...e.pts].reverse()); }
      for (const id of down.slice(0, down.indexOf(meet)).reverse()) { const e = this.edges.get(id); if (!e) return null; pts = pts.concat(e.pts); }
      return pts;
    }
    at(pts, dist) { let acc = 0; for (let i = 1; i < pts.length; i++) { const l = Math.hypot(pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1]); if (acc + l >= dist) { const t = l ? (dist - acc) / l : 0; return [pts[i - 1][0] + (pts[i][0] - pts[i - 1][0]) * t, pts[i - 1][1] + (pts[i][1] - pts[i - 1][1]) * t]; } acc += l; } return pts[pts.length - 1]; }
    drawPacket(g, pts, len, dist) {
      const tail = 54, a = Math.max(0, dist - tail), seg = []; let acc = 0;
      seg.push(this.at(pts, a));
      for (let i = 1; i < pts.length; i++) { acc += Math.hypot(pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1]); if (acc > a && acc < dist) seg.push(pts[i]); }
      const [hx, hy] = this.at(pts, dist); seg.push([hx, hy]);
      setMarkup(g, `<path class="trail" d="M${seg.map(p => p[0].toFixed(1) + ' ' + p[1].toFixed(1)).join('L')}"/><path class="head" d="M${hx} ${hy - 5}L${hx + 5} ${hy}L${hx} ${hy + 5}L${hx - 5} ${hy}Z"/>`);
    }
    pill(to, kind, text, stay = 0, from = '') {
      const it = [{ n: this.M.dir, ...this.L.hub }, ...this.L.items].find(i => i.n.id === to); if (!it) return;
      // v3.1 (A6): the pill sits inside its own node, at the right end of the first row that has room for it,
      // and shortens ("★ dispatch ↓" → "dispatch ↓" → "↓") before it would cover anything. It never touches another node.
      const n = it.n, hub = n.id === this.M.dir.id, tier = hub ? 'hub' : it.tier, pw = t => Math.ceil(t.length * AM_CH + 12);
      const parts = text.split(' '), vars = [...new Set([text, parts.length > 2 ? parts.slice(1).join(' ') : '', parts[parts.length - 1]].filter(Boolean))];
      const lines = hub ? 1 : Math.max(1, Math.round((it.h - (tier === 'chip' ? 28 : tier === 'line' ? 44 : 62)) / 16) + 1);
      const rowsN = hub ? (n.model ? 3 : 2) : lines + (tier === 'chip' ? 0 : tier === 'line' ? 1 : 2), top = it.y + (it.h - rowsN * 16) / 2;
      const right = it.x + it.w - (hub ? 12 : 8), f11 = AM_CH;
      const used1 = hub ? 44 + 8 * AM_CH * 1.25 : lines > 1 ? Infinity : 11 + 14 + 5 + amTitleW(n), res1 = tier === 'chip' ? 20 : 0;
      const used2 = tier === 'chip' || it.head || it.hidden || (it.sum && it.sum.n) ? Infinity : hub ? Infinity : it.r2w || 11 + (2 + amWord(n).length + 5 + (n.st === 'unknown' ? amTimeWord(n).length + 1 : 0) + (tier === 'line' ? n.model.length + 1 : 0)) * f11 + 24;
      const rowsC = [{ free: it.w - 8 - used1 - res1, x: right - res1, y: top }, { free: it.w - 8 - used2, x: right, y: top + lines * 16 }];
      let put = null;
      for (const v of vars) { for (const r of rowsC) if (r.free >= pw(v) + 4) { put = { v, r }; break; } if (put) break; }
      if (!put) put = { v: vars[vars.length - 1], r: { x: right - res1, y: top + (lines - 1) * 16 } };
      const p = document.createElement('span'); p.className = `am3-pill k-${kind}`; setMarkup(p, rmR(put.v)); p.dataset.to = to; p.dataset.from = from; if (from === to) p.classList.add('is-inside'); p.setAttribute('aria-label', text); this.canvas.append(p);
      const w = pw(put.v), x = Math.max(it.x + 3, put.r.x - w), y = put.r.y;
      p.style.transform = `translate(${x.toFixed(0)}px,${y.toFixed(0)}px)`;
      p._pill = { to, kind, text, stay, from, born: performance.now() };   // v3.2.5 (item 10): what a redraw needs to place it again
      if (stay) setTimeout(() => { p.classList.add('is-out'); setTimeout(() => p.remove(), 220); }, stay);
      return p;
    }
    /* v3.2.5 (item 10, #788) · after a redraw, each packet in flight and each pill is kept when its sender, its receiver and the
       route between them are all still drawn as they were: a packet carries on along the new route with its timing kept (the same
       duration, the same time gone), a pill is placed again in its node for the time it had left. Anything whose route is gone ends,
       and a packet that ends this way lands no pill. Nothing is added, so no more than two packets fly (D72). */
    trip(f, t) { const from = this.vis(f), to = this.vis(t); if (!from || !to) return null; if (from === to) return { from, to, pts: null }; const pts = this.route(from, to); return pts ? { from, to, pts } : null; }
    keepMotion() {
      for (const g of [...this.sig.children]) {
        const f = g._fly, r = f && this.trip(f.s.from, f.s.to);
        if (!f || !r || !r.pts || r.from !== f.from || r.to !== f.to) { if (f?.stop) f.end(); else g.remove(); continue; }
        if (f.still != null) { const len = amPolyLen(r.pts); this.drawPacket(g, r.pts, len, len * f.still); continue; }
        const at = f.anims[1]?.currentTime || 0; f.gen++; f.anims.forEach(a => a.cancel()); this.animate(g, r.pts, at);
      }
      const now = performance.now();
      for (const p of [...this.canvas.querySelectorAll(':scope > .am3-pill')]) {
        const q = p._pill; p.remove(); if (!q) continue;
        const r = q.from ? this.trip(q.from, q.to) : (this.els.has(q.to) ? { from: q.to, to: q.to } : null);
        if (!r || r.to !== q.to || (q.from && r.from !== q.from)) continue;
        const left = q.stay ? q.stay - (now - q.born) : 0; if (q.stay && left <= 0) continue;
        const n = this.pill(q.to, q.kind, q.text, left, q.from); if (n && p.dataset.landed) n.dataset.landed = p.dataset.landed;
      }
    }
    // ends everything that moves and every pill, with no landing: for a caller that redraws the map from nothing (the deck's still frames)
    clearMotion() { for (const g of [...this.sig.children]) { if (g._fly?.stop) g._fly.end(); else g.remove(); } for (const p of this.root.querySelectorAll('.am3-pill')) p.remove(); this.flying = 0; }
    // the packet's two animations along a route, `at` ms in; when it arrives it lands (the pill, the pulse, the log row)
    animate(g, pts, at = 0) {
      const f = g._fly, len = amPolyLen(pts);
      setMarkup(g, `<path class="trail" d="M${pts.map(p => p[0].toFixed(1) + ' ' + p[1].toFixed(1)).join('L')}"/><path class="head" d="M0 -5L5 0L0 5L-5 0Z"/>`);
      const [trail, head] = g.children; let acc = 0;
      const kf = pts.map((p, i) => { if (i) acc += Math.abs(p[0] - pts[i - 1][0]) + Math.abs(p[1] - pts[i - 1][1]); return { transform: `translate(${p[0].toFixed(1)}px, ${p[1].toFixed(1)}px)`, offset: i === pts.length - 1 ? 1 : Math.min(1, acc / (len || 1)) }; });
      const gen = ++f.gen;
      const ta = trail.animate([{ opacity: 0 }, { opacity: .45, offset: .12 }, { opacity: .45, offset: .85 }, { opacity: 0 }], { duration: f.dur, easing: 'linear', fill: 'both' });
      const ha = head.animate(kf, { duration: f.dur, easing: 'ease-in-out', fill: 'both' });
      if (at) { ta.currentTime = at; ha.currentTime = at; }
      f.anims = [ta, ha];
      ha.finished.then(() => { if (f.gen === gen) { f.stop(); f.land(); } }, () => { if (f.gen === gen) f.stop(); });
    }
    // a frozen moment for a still frame: the packet partway along its route
    freeze(s) {
      const from = this.vis(s.from), to = this.vis(s.to); if (!from || !to) return;
      // both ends are inside one folded tile: nothing travels, the tile gets the pill
      if (from === to) { this.pill(to, s.kind, s.text, 0, from); return; }
      const pts = this.route(from, to); if (!pts) return;
      // D72: a still frame obeys the same limit as the live map: two packets in flight; a third event is shown landed, by its pill alone
      if (this.sig.querySelectorAll('.head').length >= AM_FLY_MAX) { if (s.pill !== false) this.pill(to, s.kind, s.text, 0, from); const p = this.canvas.lastElementChild; if (p?.classList.contains('am3-pill')) p.dataset.landed = '1'; return; }
      const NS = 'http://www.w3.org/2000/svg', g = document.createElementNS(NS, 'g'); g.setAttribute('class', `k-${s.kind}`); this.sig.append(g);
      g._fly = { s, from, to, still: s.t ?? 0.6 };
      const len = amPolyLen(pts); this.drawPacket(g, pts, len, len * (s.t ?? 0.6));
      if (s.pill !== false) this.pill(to, s.kind, s.text, 0, from);
    }
    // a live event from Orca comms: one packet, one landing pulse, one pill, one log row
    signal(s) {
      const from = this.vis(s.from), to = this.vis(s.to); if (!from || !to) return false;
      const land = () => { this.pill(to, s.kind, s.text, 2600, from); const el = this.els.get(to); if (el) { el.classList.remove('is-hit'); void el.offsetWidth; el.classList.add('is-hit'); } this.cfg.onSignal?.(s, this); };
      const pts = from === to ? null : this.route(from, to);
      if (!pts || (this.flying || 0) >= AM_FLY_MAX || matchMedia('(prefers-reduced-motion: reduce)').matches) { land(); return true; }
      // v3.1 (D57, D63): the packet costs no script while it flies. The route is drawn once; the head is one transform animation
      // along it (keyframes at the route's corners, spaced by distance) and the lit route one opacity animation. No frame loop.
      if (!document.createElementNS('http://www.w3.org/2000/svg', 'path').animate) { land(); return true; }
      const NS = 'http://www.w3.org/2000/svg', g = document.createElementNS(NS, 'g'); g.setAttribute('class', `k-${s.kind}`); this.sig.append(g);
      this.flying = (this.flying || 0) + 1;
      const f = g._fly = { s, from, to, dur: amPacketMs(amPolyLen(pts)), gen: 0, anims: [], land, done: false };
      f.stop = () => { if (f.done) return; f.done = true; this.flying = Math.max(0, (this.flying || 0) - 1); g.remove(); };
      f.end = () => { f.gen++; f.anims.forEach(a => a.cancel()); f.stop(); };
      this.animate(g, pts);
      return true;
    }
    setState(id, stt) { const n = this.M.byId.get(id); if (!n) return; const walk = x => { if (x.id === id) x.st = stt; (x.kids || []).forEach(walk); }; const conc = !this.data.concierge ? [] : Array.isArray(this.data.concierge) ? this.data.concierge : [this.data.concierge]; [this.data.director, ...conc, ...(this.data.analysts || []), ...(this.data.scouts || []), ...(this.data.orphans || []), ...(this.data.leads || [])].forEach(walk); this.layout(); }
    addAgent(parentId, node) { const walk = x => { if (x.id === parentId) (x.kids ||= []).push(node); (x.kids || []).forEach(walk); }; this.data.leads.forEach(walk); this.layout(); }
    removeAgent(id) { const walk = x => { if (x.kids) { x.kids = x.kids.filter(k => k.id !== id); x.kids.forEach(walk); } }; this.data.leads.forEach(walk); if (this.sel === id) this.sel = null; this.layout(); }
  }

  // the engine's exports (D60). AM_CH is the measured width of one 12 px character; read it after amMeasure().
  window.CEAM = { AM_ROLES, AM_STATES, AM_SGK, amSg, amWord, amTimeWord, AM_HEALTH, amHealth, amTier, AM_SILENT_MIN, amRouteText, amSilent, amFallback, AM_HOLLOW, AM_RCLS, AMK_STD, AMK_TIGHT, amAtt, amModel, amAncestors, amDesc, amPacketMs, amMeasure, amTiers, amTitleW, amNeedW, amNodeH, amHubBox, amStack, amCrown, amSpine, amPolyLen, amScore, amStretch, amLayout, amVisCount, amAuto, amPath, AM_FLY_MAX, AM_HIT, amHitAreas, AgentMap, amGlyph, amRcls, get AM_CH() { return AM_CH; } };
})();
