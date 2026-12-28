
(() => {
  const meta = typeof document !== 'undefined' && document && document.querySelector?.('meta[name="om-deployment"]');
  const deployment = Object.freeze({
    dev: '', edge: '', workstations: [], viewer: '', preview: '', reservedLabels: [], lanExample: '',
    owner: 'owner', githubUser: '',
    ...JSON.parse(meta?.content || '{}'),
  });
  const PROV_PATH = {
    claude: '<g transform="scale(.6667)"><path d="m4.7144 15.9555 4.7174-2.6471.079-.2307-.079-.1275h-.2307l-.7893-.0486-2.6956-.0729-2.3375-.0971-2.2646-.1214-.5707-.1215-.5343-.7042.0546-.3522.4797-.3218.686.0608 1.5179.1032 2.2767.1578 1.6514.0972 2.4468.255h.3886l.0546-.1579-.1336-.0971-.1032-.0972L6.973 9.8356l-2.55-1.6879-1.3356-.9714-.7225-.4918-.3643-.4614-.1578-1.0078.6557-.7225.8803.0607.2246.0607.8925.686 1.9064 1.4754 2.4893 1.8336.3643.3035.1457-.1032.0182-.0728-.164-.2733-1.3539-2.4467-1.445-2.4893-.6435-1.032-.17-.6194c-.0607-.255-.1032-.4674-.1032-.7285L6.287.1335 6.6997 0l.9957.1336.419.3642.6192 1.4147 1.0018 2.2282 1.5543 3.0296.4553.8985.2429.8318.091.255h.1579v-.1457l.1275-1.706.2368-2.0947.2307-2.6957.0789-.7589.3764-.9107.7468-.4918.5828.2793.4797.686-.0668.4433-.2853 1.8517-.5586 2.9021-.3643 1.9429h.2125l.2429-.2429.9835-1.3053 1.6514-2.0643.7286-.8196.85-.9046.5464-.4311h1.0321l.759 1.1293-.34 1.1657-1.0625 1.3478-.8804 1.1414-1.2628 1.7-.7893 1.36.0729.1093.1882-.0183 2.8535-.607 1.5421-.2794 1.8396-.3157.8318.3886.091.3946-.3278.8075-1.967.4857-2.3072.4614-3.4364.8136-.0425.0304.0486.0607 1.5482.1457.6618.0364h1.621l3.0175.2247.7892.522.4736.6376-.079.4857-1.2142.6193-1.6393-.3886-3.825-.9107-1.3113-.3279h-.1822v.1093l1.0929 1.0686 2.0035 1.8092 2.5075 2.3314.1275.5768-.3218.4554-.34-.0486-2.2039-1.6575-.85-.7468-1.9246-1.621h-.1275v.17l.4432.6496 2.3436 3.5214.1214 1.0807-.17.3521-.6071.2125-.6679-.1214-1.3721-1.9246L14.38 17.959l-1.1414-1.9428-.1397.079-.674 7.2552-.3156.3703-.7286.2793-.6071-.4614-.3218-.7468.3218-1.4753.3886-1.9246.3157-1.53.2853-1.9004.17-.6314-.0121-.0425-.1397.0182-1.4328 1.9672-2.1796 2.9446-1.7243 1.8456-.4128.164-.7164-.3704.0667-.6618.4008-.5889 2.386-3.0357 1.4389-1.882.929-1.0868-.0062-.1579h-.0546l-6.3385 4.1164-1.1293.1457-.4857-.4554.0608-.7467.2307-.2429 1.9064-1.3114Z"/></g>',
    codex: '<g transform="scale(.6667)"><path d="M22.2819 9.8211a5.9847 5.9847 0 0 0-.5157-4.9108 6.0462 6.0462 0 0 0-6.5098-2.9A6.0651 6.0651 0 0 0 4.9807 4.1818a5.9847 5.9847 0 0 0-3.9977 2.9 6.0462 6.0462 0 0 0 .7427 7.0966 5.98 5.98 0 0 0 .511 4.9107 6.051 6.051 0 0 0 6.5146 2.9001A5.9847 5.9847 0 0 0 13.2599 24a6.0557 6.0557 0 0 0 5.7718-4.2058 5.9894 5.9894 0 0 0 3.9977-2.9001 6.0557 6.0557 0 0 0-.7475-7.0729zm-9.022 12.6081a4.4755 4.4755 0 0 1-2.8764-1.0408l.1419-.0804 4.7783-2.7582a.7948.7948 0 0 0 .3927-.6813v-6.7369l2.02 1.1686a.071.071 0 0 1 .038.052v5.5826a4.504 4.504 0 0 1-4.4945 4.4944zm-9.6607-4.1254a4.4708 4.4708 0 0 1-.5346-3.0137l.142.0852 4.783 2.7582a.7712.7712 0 0 0 .7806 0l5.8428-3.3685v2.3324a.0804.0804 0 0 1-.0332.0615L9.74 19.9502a4.4992 4.4992 0 0 1-6.1408-1.6464zM2.3408 7.8956a4.485 4.485 0 0 1 2.3655-1.9728V11.6a.7664.7664 0 0 0 .3879.6765l5.8144 3.3543-2.0201 1.1685a.0757.0757 0 0 1-.071 0l-4.8303-2.7865A4.504 4.504 0 0 1 2.3408 7.872zm16.5963 3.8558L13.1038 8.364 15.1192 7.2a.0757.0757 0 0 1 .071 0l4.8303 2.7913a4.4944 4.4944 0 0 1-.6765 8.1042v-5.6772a.79.79 0 0 0-.407-.667zm2.0107-3.0231l-.142-.0852-4.7735-2.7818a.7759.7759 0 0 0-.7854 0L9.409 9.2297V6.8974a.0662.0662 0 0 1 .0284-.0615l4.8303-2.7866a4.4992 4.4992 0 0 1 6.6802 4.66zM8.3065 12.863l-2.02-1.1638a.0804.0804 0 0 1-.038-.0567V6.0742a4.4992 4.4992 0 0 1 7.3757-3.4537l-.142.0805L8.704 5.459a.7948.7948 0 0 0-.3927.6813zm1.0976-2.3654l2.602-1.4998 2.6069 1.4998v2.9994l-2.5974 1.4997-2.6067-1.4997Z"/></g>',
    antigravity: '<g transform="scale(.6667)"><path d="M21.751 22.607c1.34 1.005 3.35.335 1.508-1.508C17.73 15.74 18.904 1 12.037 1 5.17 1 6.342 15.74.815 21.1c-2.01 2.009.167 2.511 1.507 1.506 5.192-3.517 4.857-9.714 9.715-9.714 4.857 0 4.522 6.197 9.714 9.715z"/></g>',
  };
  /* ==========================================================================
     CORE HELPERS
     ========================================================================== */
  /* v3.2.1 · every helper escapes what it is given. A string argument is text: it is written through esc(), in text and in
     attribute values alike, so data can never become markup. Markup that is meant (another helper's output, a page's own
     controls) is passed as raw(html): esc() writes it as it is, and nothing is escaped twice. A list of attributes (attrs) is
     taken only as raw(). An address goes through url(): http, https or a path on this site; a picture may also be a data:image
     or blob: address; anything else becomes "#". */
  class Html { constructor(s) { this.html = s; } toString() { return this.html; } }
  const raw = s => { if (s instanceof Html) return s; const t = String(s ?? ''); return t ? new Html(t) : ''; };
  const esc = s => s instanceof Html ? s.html : String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
  const at = a => a instanceof Html ? ' ' + a.html : '';
  const url = (u, img = false) => { const t = String(u ?? '').trim(); return /^https?:\/\//i.test(t) || (img && /^(data:image\/(png|jpeg|gif|webp|avif|svg\+xml)[;,]|blob:)/i.test(t)) || (!/^[a-z][a-z0-9+.-]*:/i.test(t) && !/^[\\/]{2}|^\\|[\u0000-\u001f]/.test(t)) ? esc(t) : '#'; };
  /* v3.2.3 · no HTML-string sink in the shared code. Markup becomes nodes only through the one function the page passes in, once,
     with useSink(fn): fn(markup) returns a DocumentFragment of the markup parsed as HTML. That is exactly the site's CESite.nodes
     (om-site.js: a <template>), so the site passes it unchanged. For an SVG context (an <svg> or a <g>) the helpers wrap the
     markup in an <svg> root, so the parser gives SVG elements, and hand back that root's children. setMarkup(el, markup)
     replaces el's content with those nodes. */
  const SVG_NS = 'http://www.w3.org/2000/svg';
  let SINK = null;
  const useSink = fn => { SINK = typeof fn === 'function' ? fn : null; };
  const toNodes = (ctx, markup) => {
    if (!SINK) throw new Error('CEUI: no sink; the page calls CEUI.useSink(fn) first');
    if (ctx && ctx.namespaceURI === SVG_NS) {
      const root = SINK(`<svg xmlns="${SVG_NS}">${String(markup)}</svg>`).firstElementChild, out = document.createDocumentFragment();
      if (root) out.append(...root.childNodes);
      return out;
    }
    return SINK(String(markup));
  };
  const setMarkup = (el, markup) => {
    el.replaceChildren(toNodes(el, markup));
    if (el && el.isConnected) {
      const bar = el.closest && el.closest('.utb');
      if (bar) utbStatusTips(bar);
      else if (el.querySelector && el.querySelector('.utb-status > span')) utbStatusTips(el);
      if (!el.classList?.contains('am3-n') && !el.closest?.('.am3-canvas')) scrollMount(el);
    }
    return el;
  };
  const provIc = (p, cls = 'prov-ic') => `<svg class="${esc(cls)}" viewBox="0 0 16 16" aria-hidden="true" data-identity="${esc(p)}">${Object.hasOwn(PROV_PATH, p) ? PROV_PATH[p] : ''}</svg>`;
  const ic = (name, cls = '') => `<svg class="ic ${esc(cls)}" viewBox="0 0 16 16" aria-hidden="true"><use href="#ic-${esc(name)}"/></svg>`;
  // D46, D69, D74: working = ◐ (info blue), in review = i (review white), finished = ✓, failed = ✕, waiting on j3w1 = !, idle = ·,
  // info = → (its own glyph since D74; never i), queued = ○. No two states share a glyph. GLYPH is the character for plain text
  // (labels read aloud, logs); on screen sg() draws the shape of the same name, so every device shows the same mark.
  const GLYPH = { ok: '✓', warn: '!', working: '◐', info: '→', review: 'i', danger: '✕', neutral: '·', queued: '○', loading: '◌' };
  const toneCls = t => t === 'working' ? 'info' : t === 'loading' || t === 'unknown' ? 'neutral' : t; // loading and unknown have their own shapes and the neutral tone (C26: one glyph, one tone)
  // C30: two marks that are not states (seat health). They have a shape and no tone of their own.
  // v3.2.3 (item 11, #797): unknown = ? in a hollow ring, a seat whose state is not reported or not recognised; never the idle ·
  const SG_MARKS = { absent: '∅', fallback: '↳', silent: '⧖', unknown: '?' };
  const sgName = tone => Object.hasOwn(GLYPH, tone) || Object.hasOwn(SG_MARKS, tone) ? tone : 'neutral';
  const sg = (tone, cls = '') => `<i class="sg${cls ? ' ' + esc(cls) : ''} t-${esc(toneCls(tone))} g-${sgName(tone)}" aria-hidden="true"></i>`;
  // the same mark where no tone class may colour it (it takes the colour of its text)
  const sgPlain = (tone, cls = '') => `<i class="sg${cls ? ' ' + esc(cls) : ''} g-${sgName(tone)}" aria-hidden="true"></i>`;
  // H1 (v3.2): the role marks the served face does not hold are shapes, like the status glyphs. RM maps the
  // character (still used in plain text: names read aloud, logs) to its shape; rm() draws one mark, rmR() swaps every such
  // character in the text of a piece of HTML without changing attributes. Pass raw(html) to rmR for markup.
  // A plain string is text and is escaped first.
  const RM = { '★': 'star', '◎': 'target', '⚒': 'tools', '⌕': 'lens', '✎': 'pencil', '▤': 'lines', '◈': 'concierge' }, RM_RE = /[★◎⚒⌕✎▤◈]/g;
  const rm = (ch, cls = '') => Object.hasOwn(RM, ch) ? `<i class="rm m-${RM[ch]}${cls ? ' ' + esc(cls) : ''}" aria-hidden="true" data-rm="${ch}"></i>` : esc(ch);
  const rmR = html => esc(html).split(/(<[^>]*>)/).map((t, i) => i % 2 ? t : t.replace(RM_RE, m => rm(m))).join('');
  // status mark = glyph + word, no box (D44 end-state marks follow the same rule)
  const st = (tone, label) => `<span class="st p-${esc(tone)}">${sg(tone)}<span>${esc(label)}</span></span>`;
  const badge = (tone, label) => `<span class="badge p-${esc(tone)}">${sgPlain(tone)}<span>${esc(label)}</span></span>`;
  const kindInline = (icon, label, brand = '') => brand
    ? `<span class="kind-inline"><svg class="brand-ic" data-identity="${esc(brand)}" viewBox="0 0 16 16" aria-hidden="true"><use href="#ic-${esc(icon)}"/></svg><span>${esc(label)}</span></span>`
    : `<span class="kind-inline">${ic(icon, 'ic-xs')}<span>${esc(label)}</span></span>`;
  const gitSym = (kind, word, done = false) => kind === 'merge'
    ? `<span class="git-sym is-merged" data-identity="git-merged">${ic('merged', 'ic-xs')}<span>${esc(word)}</span></span>`
    : kind === 'unmerged' ? `<span class="git-sym is-unmerged">${ic('merge', 'ic-xs')}<span>${esc(word)}</span></span>`
    : `<span class="git-sym${done ? ' is-done' : ''}">${ic(kind, 'ic-xs')}<span>${esc(word)}</span></span>`;
  const diff = (add, del) => `<span class="diff" aria-label="ahead ${esc(add)}, behind ${esc(del)}"><span class="${add > 0 ? 'diff-add' : 'diff-zero'}">+${esc(add)}</span><span class="diff-sep">/</span><span class="${del > 0 ? 'diff-del' : 'diff-zero'}">−${esc(del)}</span></span>`;
  const LANES = { 'os': 0, pod: 1 };
  const laneOf = name => Object.hasOwn(LANES, name) ? LANES[name] : [...String(name)].reduce((a, c) => (a * 31 + c.charCodeAt(0)) >>> 0, 7) % 6;
  // a repository name always carries its Agent Map lane colour (identity, never a status)
  const repo = name => `<span class="repo" data-identity="repo" data-lane="${laneOf(name)}"><i aria-hidden="true"></i>${esc(name)}</span>`;
  // #750 (One top-bar style) → issue number in heading weight, its name beside it; v3.2.14: preserve space before non-bracketed titles (#660 S1: …)
  const iss = s => esc(s).replace(/^(#\d+)(\s*)(\(.*?\))?/, (m, n, sp, nm) => `<span class="iss">${n}</span>${nm ? ' ' + nm : sp}`);
  // what the bar shows when a page passes no count: the page (or the deck) sets it once from its own data
  const DEFAULTS = { working: 0, inbox: { cards: [], posts: [] } };
  const tierOf = W => W < 600 ? 'compact' : W < 900 ? 'medium' : W < 1280 ? 'expanded' : W < 2200 ? 'wide' : 'ultra';
  // A1 (v3.1): the pointer belongs to the device, not the width. The real site uses @media (pointer: coarse);
  // in the deck a frame is given a pointer: touch for the phone, Fold and tablet-portrait widths, mouse for the rest.
  const isTouch = W => W < 800;

  const PLACES = [['work', 'Work', 'work-opt1'], ['browser', 'Browser', 'globe'], ['phone', 'Phone', 'phone']];

  /* ==========================================================================
     NEEDS YOU INBOX (v3.2 · A) · one list behind a count in the top bar, on every page:
     every open card, then every Plan so far post not yet opened on the site, from every plan.
     A card leaves when it is answered; a post leaves when its page has been opened.
     Row shape: { kind, icon, brand, plan, title, sub, age, href, note }
     ========================================================================== */
  const INBOX_KIND_WORD = Object.freeze({ card: '', board: 'waiting' });
  const inboxKindWord = (kind, post = false) => post ? 'Plan so far' : (Object.hasOwn(INBOX_KIND_WORD, kind) ? INBOX_KIND_WORD[kind] : '');
  const inboxCount = inbox => inbox.cards.length + inbox.posts.length;
  const inboxName = inbox => { const c = inbox.cards.length, p = inbox.posts.length; return c + p ? `Needs you: ${c} to answer, ${p} ${p === 1 ? 'post' : 'posts'} not opened` : 'Needs you: nothing open'; };
  function inboxList(inbox, id = 'inbox') {
    const row = (r, post) => {
      const kw = inboxKindWord(r.kind, post), parts = [r.plan, kw, r.sub, r.note].filter(Boolean);
      return listRow({ href: `#${r.href}`, go: true, attrs: raw(`data-inbox-row="${post ? 'post' : 'card'}"`),
        icon: raw(r.brand ? `<svg class="brand-ic" data-identity="${esc(r.brand)}" viewBox="0 0 16 16" aria-hidden="true"><use href="#ic-${esc(r.icon)}"/></svg>` : ic(r.icon || (post ? 'file' : 'steps'), 'ic-sm')),
        title: raw(iss(r.title)), meta: [parts.join(' · ')], end: raw(`<span class="inbox-age">${esc(r.age)}</span>`) });
    };
    const grp = (heading, listLabel, note, rows, post) => rows.length ? `<div class="inbox-grp"><b>${post ? '' : sg('warn')}${heading}</b><span>${note}</span></div>${listRows(listLabel, rows.map(r => raw(row(r, post))))}` : '';
    const n = inboxCount(inbox), nc = inbox.cards.length, np = inbox.posts.length;
    return `<div class="inbox" id="${esc(id)}" role="dialog" aria-label="Needs you" data-inbox tabindex="-1">
      <div class="inbox-hd"><h3>Needs you <span class="hd-n">${n}</span></h3><button type="button" class="btn ghost ibtn sm" data-inbox-toggle aria-label="Close the list">${ic('close', 'ic-xs')}</button></div>
      <div class="inbox-body t-scroll" tabindex="0" role="region" aria-label="Needs you: ${n} ${n === 1 ? 'item' : 'items'}">${n ? grp(`${nc} to answer`, 'To answer', 'open · oldest first', inbox.cards, false) + grp(`${np} ${np === 1 ? 'post' : 'posts'} not opened`, 'Posts not opened', 'Plan so far · newest first', inbox.posts, true)
        : `<div class="empty inline"><span class="eg t-ok">${sg('ok')}</span><b>Nothing needs you</b><span>Nothing open to answer and every Plan so far post has been opened.</span></div>`}</div>
    </div>`;
  }

  /* ==========================================================================
     SHARED TOP BAR (D44 Option A) + TAB STRIP · one DOM, reflowed by container width
     ========================================================================== */
  const DEFAULT_MORE_MENU = [
    { label: 'System', href: '#/system/' + deployment.dev, icon: 'sys', note: '1 note' },
    { label: 'Previews', href: '#/previews', icon: 'prev', note: '0 running' },
    { label: 'Files', href: '#/files', icon: 'file', note: '14' },
    { label: 'Passwords', href: '#/passwords/sign-ins', icon: 'key', note: '2 sign-ins' },
    { sep: true },
    { label: 'Machine', href: '#/system/machine', icon: 'usage', note: 'calm' },
  ];
  function topBar(o = {}) {
    const {
      active = 'work', subject = 'agents', glyph = 'working', short = `${DEFAULTS.working} working`, long = `Agents · ${DEFAULTS.working} working`, fill = '',
      status = 'updated 16:18', tone = 'ok', live = 'live', stopped = false, proved = true, checkingTip = 'Checking status…', menu = '', moreItems = null, inbox = DEFAULTS.inbox, uid = 0,
    } = o;
    const place = PLACES.find(p => p[0] === active) || PLACES[0];
    const fresh = live === 'stale' ? sg('info') : live === 'busy' ? sg('working') : tone === 'warn' ? sg('warn') : tone === 'danger' ? sg('danger') : '<i class="live-dot" aria-hidden="true"></i>';
    const nav = `<nav class="utb-nav" aria-label="Primary pages">${PLACES.map(([k, w, icon]) => `<a class="utb-link" href="#/${k}"${active === k ? ' aria-current="page"' : ''}>${ic(icon)}<span>${w}</span></a>`).join('')}</nav>`;
    const placeBtn = `<button type="button" class="btn utb-place" aria-haspopup="menu" aria-label="Page: ${place[1]}. Switch page">${ic(place[2])}<span class="utb-place-n">${place[1]}</span>${ic('down', 'ic-xs')}</button>`;
    const statusHtml = `<div class="utb-status" role="status"${live === 'busy' ? ' aria-busy="true"' : ''}>${fresh}${ic(subject, 'ic-sm')}<span>${esc(status)}</span></div>`;
    const ctl = `<span class="split">
      <button type="button" class="btn utb-ctl-main ${fill ? 'st-' + esc(fill) : ''}" aria-label="${esc(long)}">${sg(glyph)}<span class="utb-ctl-txt"><span class="l-long">${esc(long)}</span><span class="l-short">${esc(short)}</span></span></button>
      <button type="button" class="btn utb-ctl-dd" aria-label="Control menu" aria-haspopup="menu" aria-expanded="${menu === 'ctl' ? 'true' : 'false'}">${ic('down', 'ic-xs')}</button>
    </span>`;
    const stopUnproved = proved === false || stopped === null;
    const safety = stopUnproved
      ? `<button type="button" class="btn danger utb-stop" aria-disabled="true" data-unproved="true" data-tip="${esc(checkingTip)}" aria-label="Stop agents: checking status">${ic('stop', 'ic-sm')}<span>Stop</span></button>`
      : stopped
        ? `<button type="button" class="btn ok utb-stop" aria-label="Resume agents">${ic('play', 'ic-sm')}<span>Resume</span></button>`
        : `<button type="button" class="btn danger utb-stop" aria-label="Stop agents">${ic('stop', 'ic-sm')}<span>Stop</span></button>`;
    const moreOpen = menu === 'more' || Array.isArray(menu);
    const items = Array.isArray(menu) ? menu : (Array.isArray(moreItems) ? moreItems : DEFAULT_MORE_MENU);
    const renderMoreItem = it => !it || it === '-' || it.sep
      ? '<div class="menu-sep" role="separator"></div>'
      : `<a class="menu-item" role="menuitem" href="${esc(url(it.href || '#'))}">${it.icon ? ic(it.icon, 'ic-sm') : ''}<span>${esc(it.label || '')}</span>${it.note ? `<small>${esc(it.note)}</small>` : ''}</a>`;
    const moreMenu = moreOpen ? `<div class="menu utb-menu" role="menu" aria-label="More">${items.map(renderMoreItem).join('')}</div>` : '';
    const more = `<span class="t-sel-wrap"><button type="button" class="btn ghost utb-more" aria-label="More" aria-haspopup="menu" aria-expanded="${moreOpen ? 'true' : 'false'}">${ic('more')}<span class="lbl">More</span></button>${moreMenu}</span>`;
    // v3.2 · A: the Needs you count, on every page. With a card open it carries the one amber mark of the bar; posts alone are a plain number.
    const nIn = inboxCount(inbox), inId = `inbox-${uid || active}`;
    const inboxBtn = `<button type="button" class="btn ghost utb-inbox" data-inbox-toggle data-inbox-count="${nIn}" aria-haspopup="dialog" aria-expanded="${menu === 'inbox' ? 'true' : 'false'}" aria-controls="${esc(inId)}" aria-label="${inboxName(inbox)}">${ic('inbox')}${nIn ? `<span class="utb-inbox-n">${inbox.cards.length ? sg('warn') : ''}<span>${nIn}</span></span>` : ''}</button>`;
    return `<header class="utb" data-topbar="true"${inbox === DEFAULTS.inbox ? '' : ` data-inbox-data="${esc(JSON.stringify(inbox))}"`}${Array.isArray(moreItems) && !moreOpen ? ` data-more-items="${esc(JSON.stringify(moreItems))}"` : ''}>${nav}${placeBtn}${statusHtml}${ctl}<div class="utb-spacer"></div><div class="utb-safe">${inboxBtn}${safety}${more}</div>${menu === 'inbox' ? inboxList(inbox, inId) : ''}</header>`;
  }

  function tabStrip(label, tabs, activeKey, note = '', readout = '') {
    return `<div class="sub-bar d10-tabs"><div class="sub-tabs" role="tablist" aria-label="${esc(label)}">${tabs.map(([k, w, icon, c, cls = '']) =>
      `<button type="button" class="sub-tab" role="tab" aria-selected="${activeKey === k ? 'true' : 'false'}" aria-label="${esc(w)}, ${esc(c)}">${ic(icon, 'ic-sm')}<span class="tw">${esc(w)}</span><span class="cnt ${esc(cls)}">${esc(c)}</span></button>`
    ).join('')}</div><div class="sub-spacer"></div>${readout ? `<span class="sub-readout" role="status">${esc(readout)}</span>` : ''}${note ? `<span class="sub-note">${esc(note)}</span>` : ''}</div>`;
  }
  // D44 + v3.2.14 (item 19, #978): kit owns the 7 Workboard tabs, their icons and hrefs.
  // Live mode: wbTabs(activeKey, { live: true, counts, stepsWaiting, note }) — no defaults; absent/null = no badge; usage gets '%'; '30+' drawn as given.
  // Reference mode (no live: true): keeps today's deck defaults so existing callers and frames keep their counts.
  const WB_TABS = [
    ['work', 'Dashboard', 'work-opt1', '/'],
    ['agents', 'Agents', 'map', '/agents'],
    ['releases', 'Releases', 'box', '/releases'],
    ['steps', 'Steps', 'steps', '/steps'],
    ['usage', 'Usage', 'usage', '/usage'],
    ['system', 'System', 'sys', '/system'],
    ['previews', 'Previews', 'prev', '/previews'],
  ];
  function wbTabCount(key, rawVal) {
    if (rawVal == null) return null;
    if (typeof rawVal === 'number' && Number.isInteger(rawVal) && rawVal >= 0) {
      return key === 'usage' ? `${rawVal}%` : String(rawVal);
    }
    if (typeof rawVal === 'string') {
      const s = rawVal.trim();
      if (/^\d+\+$/.test(s)) return s;
      if (key === 'usage' && /^\d+%$/.test(s)) return s;
      if (/^\d+$/.test(s)) return key === 'usage' ? `${s}%` : s;
    }
    return null;
  }
  function wbTabs(active = 'work', o = {}) {
    const isLive = !!(o && o.live === true);
    const note = o && o.note ? String(o.note) : '';
    const counts = isLive ? (o.counts && typeof o.counts === 'object' ? o.counts : {}) : {
      work: 29,
      agents: o.agents ?? DEFAULTS.working,
      releases: 7,
      steps: o.steps ?? 2,
      usage: 41,
      system: 1,
      previews: o.prev ?? 0,
    };
    const stepsWaiting = isLive ? !!o.stepsWaiting : (o.stepsWaiting ?? ((o.steps ?? 2) > 0));
    const hiSteps = !isLive && !!o.hiSteps;
    const links = WB_TABS.map(([k, w, icon, href]) => {
      const c = wbTabCount(k, Object.hasOwn(counts, k) ? counts[k] : null);
      const cur = active === k ? ' aria-current="page"' : '';
      const aria = c != null ? `${w}, ${c}` : w;
      const cls = k === 'steps' ? `${stepsWaiting ? 'has-wait' : ''}${hiSteps ? (stepsWaiting ? ' ' : '') + 'cnt-updated' : ''}` : '';
      const badgeHtml = c != null ? `<span class="cnt${cls ? ' ' + esc(cls) : ''}">${esc(c)}</span>` : '';
      return `<a class="sub-tab" href="${esc(href)}" data-focus-id="tab-${esc(k)}"${cur} aria-label="${esc(aria)}">${ic(icon, 'ic-sm')}<span class="tw">${esc(w)}</span>${badgeHtml}</a>`;
    }).join('');
    return `<nav class="sub-bar d10-tabs" aria-label="Work views"><div class="sub-tabs">${links}</div><div class="sub-spacer"></div>${note ? `<span class="sub-note">${esc(note)}</span>` : ''}</nav>`;
  }
  // v3.2.5 (item 17): the counts are production's navCounts; the page passes them (the deck: FX.passwords.counts)
  const pwTabs = (active = 'waits', n = { waits: 0, offers: 0, accounts: 0, certWarnings: 0, certExceptions: 0, proposals: 0 }) => { return tabStrip('Passwords sections', [
    ['waits', 'Sign-ins', 'key', String(n.waits), n.waits ? 'has-wait' : ''], ['offers', 'To save', 'plus', String(n.offers)], ['accounts', 'Vault', 'lock', String(n.accounts)], ['certs', 'Certificates', 'cert', String(n.certWarnings + n.certExceptions)], ['proposals', 'Default', 'clock', String(n.proposals)],
  ], active, 'China time'); };

  const filesTabs = (root = 'downloads') => tabStrip('File roots', [
    ['downloads', 'Downloads', 'up', '14'], ['evidence', 'Evidence', 'file', 'read-only'],
  ], root, root === 'downloads' ? '18 GiB free' : 'read-only · redacted');

  /* ==========================================================================
     SELECT (theme · select, D56) · the trigger is as wide as its widest option,
     counts included, and the list opens at exactly that width
     ========================================================================== */
  function tSelect({ id, label, listLabel = label, options, value, open = false }) {
    return `<div class="t-sel-wrap" data-t-select data-pop-anchor>
      <button type="button" class="t-sel-btn" role="combobox" aria-label="${esc(label)}" aria-haspopup="listbox" aria-expanded="${open ? 'true' : 'false'}" aria-controls="${esc(id)}" data-t-sel-trigger><span class="t-sel-size" aria-hidden="true">${options.map(([t, n]) => `<span><span>${esc(t)}</span><small>${esc(n)}</small></span>`).join('')}</span><span class="t-sel-val" data-t-sel-val>${esc(value)}</span>${ic('down', 'ic-xs')}</button>
      <div class="t-sel-list" id="${esc(id)}" role="listbox" aria-label="${esc(listLabel)}" data-t-sel-list data-pop${open ? '' : ' hidden'}>${options.map(([t, n]) =>
        `<button type="button" class="t-sel-opt" role="option" aria-selected="${t === value}" data-t-sel-opt="${esc(t)}"><span>${esc(t)}</span><small>${esc(n)}</small></button>`).join('')}</div></div>`;
  }

  /* ==========================================================================
     DATE PICKER (theme · date-picker 4.0.0, single date) · an editor and a
     calendar popover anchored to the field; a hidden input carries the
     form value. '' means All. Dates read the short China way (Dec 3).
     ========================================================================== */
  const MON = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'], DOW = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
  const DATE_TODAY = '2026-12-03';
  const dShort = iso => { const [, m, d] = iso.split('-').map(Number); return `${MON[m - 1]} ${d}`; };
  function dateCal(y, m, sel = '', today = DATE_TODAY) {
    const lead = (new Date(Date.UTC(y, m - 1, 1)).getUTCDay() + 6) % 7, days = new Date(Date.UTC(y, m, 0)).getUTCDate();
    y = +y; m = +m; sel = String(sel); today = String(today);
    const iso = d => `${y}-${String(m).padStart(2, '0')}-${String(d).padStart(2, '0')}`;
    const cells = [...Array(lead).fill(0), ...Array.from({ length: days }, (_, i) => i + 1)]; while (cells.length % 7) cells.push(0);
    const focusDay = sel.startsWith(iso(1).slice(0, 7)) ? sel : today.startsWith(iso(1).slice(0, 7)) ? today : iso(1);
    const rows = []; for (let i = 0; i < cells.length; i += 7) rows.push(cells.slice(i, i + 7));
    return `<div class="t-date-hd"><button type="button" class="t-date-nav prev" data-t-date-nav="-1" aria-label="Previous month">${ic('down', 'ic-xs')}</button><span class="t-date-title" aria-live="polite">${MON[m - 1]} ${y}</span><button type="button" class="t-date-nav next" data-t-date-nav="1" aria-label="Next month">${ic('down', 'ic-xs')}</button></div>
      <table class="t-date-grid" role="grid" aria-label="${MON[m - 1]} ${y}"><thead><tr>${DOW.map(d => `<th scope="col" abbr="${d}">${d.slice(0, 2)}</th>`).join('')}</tr></thead><tbody>${rows.map(r => `<tr>${r.map((d, i) => d
        ? `<td role="gridcell"${iso(d) === sel ? ' aria-selected="true"' : ''}><button type="button" class="t-date-day${iso(d) === today ? ' is-today' : ''}${iso(d) === sel ? ' is-sel' : ''}" data-t-date-day="${iso(d)}" tabindex="${iso(d) === focusDay ? 0 : -1}" aria-label="${DOW[i]} ${MON[m - 1]} ${d}${iso(d) === today ? ', today' : ''}${iso(d) === sel ? ', chosen' : ''}">${d}</button></td>`
        : '<td></td>').join('')}</tr>`).join('')}</tbody></table>
      <div class="t-date-ft"><button type="button" class="btn ghost sm" data-t-date-day="">All</button><button type="button" class="btn ghost sm" data-t-date-day="${esc(today)}">Today</button></div>`;
  }
  // v3.2.3 (C7 on Releases): hideLabel keeps the label as the field's name but out of sight (.vh), for a picker in a panel header beside a select
  function datePicker({ id, label, value = '', open = false, invalid = '', typed = '', disabled = false, help = '', hideLabel = false }) {
    value = String(value); id = esc(id);
    const [y, m] = (/^\d{4}-\d{2}-\d{2}$/.test(value) ? value : DATE_TODAY).split('-').map(Number), dis = disabled ? ' disabled' : '';
    return `<div class="t-date${invalid ? ' is-invalid' : ''}${disabled ? ' is-disabled' : ''}" data-t-date data-value="${esc(value)}" data-month="${y}-${String(m).padStart(2, '0')}">
      <label class="t-date-label${hideLabel ? ' vh' : ''}" for="${id}">${esc(label)}</label>
      <div class="t-date-box" data-pop-anchor>
        <input class="t-date-input" id="${id}" type="text" value="${esc(typed || (value ? dShort(value) : 'All'))}" autocomplete="off" spellcheck="false"${invalid ? ` aria-invalid="true" aria-describedby="${id}-msg"` : help ? ` aria-describedby="${id}-msg"` : ''}${dis}>
        <input class="t-date-native" type="hidden" name="${id}" value="${esc(value)}"${dis}>
        <button type="button" class="t-date-clear" data-t-date-clear aria-label="Clear the date, show all"${value && !disabled ? '' : ' hidden'}>${ic('close', 'ic-xs')}</button>
        <button type="button" class="t-date-btn" data-t-date-toggle aria-label="Choose a date" aria-haspopup="dialog" aria-expanded="${open ? 'true' : 'false'}" aria-controls="${id}-cal"${dis}>${ic('cal', 'ic-sm')}</button>
        <div class="t-date-cal" id="${id}-cal" role="dialog" aria-label="Choose a date" data-pop${open ? '' : ' hidden'}>${dateCal(y, m, value)}</div>
      </div>
      ${invalid ? `<span class="t-date-msg" id="${id}-msg">${sg('danger')}<span>${esc(invalid)}</span></span>` : help ? `<span class="t-date-help" id="${id}-msg">${esc(help)}</span>` : ''}
    </div>`;
  }

  // G1 · clickable list row. The whole row is one link (href) or one button. meta: one string or a list of lines;
  // end: trailing badges or marks (HTML); go: a › at the end. state holds hover, active or focus still for a kit picture.
  // I7 (v3.2) · the two-line row: ends is an end column, one cell per line (ends[0] beside the title, ends[1] beside the meta line);
  // action: { icon, label, attrs } is one more control after the row, as tall as both lines. It is a sibling of the row, never
  // inside it (a button cannot sit in a link), so the row stays one target and the action another.
  const listRow = ({ href = '', title, meta = [], end = '', ends = null, icon = '', current = false, disabled = false, go = false, state = '', attrs = '', action = null }) => {
    const endHtml = ends ? `<span class="lrow-end col">${ends.map(e => `<span class="lrow-e">${esc(e)}</span>`).join('')}</span>` : end ? `<span class="lrow-end">${esc(end)}</span>` : '';
    const inner = `${icon ? `<span class="lrow-ic">${esc(icon)}</span>` : ''}<span class="lrow-main"><span class="lrow-t">${esc(title)}</span>${[].concat(meta).filter(Boolean).map(m => `<span class="lrow-m">${esc(m)}</span>`).join('')}</span>${endHtml}${go ? `<span class="lrow-go" aria-hidden="true">${ic('down', 'ic-xs')}</span>` : ''}`;
    const a = `class="lrow${ends ? ' two' : ''}${state ? ' is-' + esc(state) : ''}"${current ? ' aria-current="true"' : ''}${at(attrs)}`;
    const row = href ? (disabled ? `<a ${a} role="link" aria-disabled="true">${inner}</a>` : `<a ${a} href="${url(href)}">${inner}</a>`) : `<button type="button" ${a}${disabled ? ' disabled' : ''}>${inner}</button>`;
    return action ? `<span class="lrow-wrap">${row}<button type="button" class="btn ghost ibtn lrow-act" aria-label="${esc(action.label)}" data-tip="${esc(action.label)}"${at(action.attrs)}${disabled ? ' disabled' : ''}>${ic(action.icon || 'more', 'ic-sm')}</button></span>` : row;
  };
  /* I3 (v3.2) · timeline: a list on a vertical rail. Each item has a 24 px node (an icon or a kind mark) and a G1 row; a 1 px rail
     joins a node to the next and stops at the last item. At a desk the end cells of every row take the same columns, so amounts
     and states line up down the list; under 600 px they stack as the row's end column. items: listRow options plus node (HTML),
     tone ('ok' | 'warn' | 'danger' | 'info' | 'review' | '') */
  const timeline = (label, items) => `<ol class="tline" aria-label="${esc(label)}">${items.map(({ node = '', tone = '', ...r }) => `<li class="tline-i"><span class="tline-n${tone ? ' t-' + esc(tone) : ''}" aria-hidden="true">${esc(node)}</span>${listRow(r)}</li>`).join('')}</ol>`;
  /* I2 (v3.2) · stacked bar: one bar split into parts. A part is a status tone (ok, review, danger, warn, info, neutral) or a chart
     series (s1…s4) or free space (free). It always has its total as text, a name that reads the parts, and a legend where each
     part has its glyph or swatch, its word and its number: colour never stands alone, and the legend is in the bar's order.
     stackBar({ label, parts: [{ name, n, tone | series }], unit, total, fmt }) */
  const stackBar = ({ label, parts, unit = '', total = null, fmt = n => String(n), legend = true, id = '' }) => { const sum = parts.reduce((a, x) => a + x.n, 0), tot = total == null ? sum : total, live = parts.filter(x => x.n > 0), k = x => esc(x.series || (x.tone ? 'k-' + x.tone : 'k-neutral'));
    const words = `${label}: ${fmt(tot)}${unit ? ' ' + unit : ''}. ${live.length ? live.map(x => `${fmt(x.n)} ${x.name}`).join(', ') : 'Nothing yet'}.`;
    return `<div class="sbar" data-sbar${id ? ` id="${esc(id)}"` : ''}><div class="sbar-hd"><span class="sbar-l">${esc(label)}</span><span class="sbar-t"><b>${esc(fmt(tot))}</b>${unit ? ' ' + esc(unit) : ''}</span></div>
      <div class="sbar-track" role="img" aria-label="${esc(words)}">${live.length ? live.map(x => `<span class="sbar-seg ${k(x)}" style="flex-grow:${+x.n}" data-n="${+x.n}" data-tip="${esc(`${fmt(x.n)} ${x.name}`)}"></span>`).join('') : `<span class="sbar-seg free" style="flex-grow:1" data-n="0"></span>`}</div>
      ${legend ? `<ul class="sbar-key" aria-hidden="true">${parts.length && sum ? parts.map(x => `<li${x.n ? '' : ' class="is-zero"'}>${x.series || !x.tone ? `<i class="ch-sw ${esc(x.series || 'k-neutral')}"></i>` : sg(x.tone)}<span>${esc(x.name)}</span><b>${esc(fmt(x.n))}</b></li>`).join('') : `<li class="is-zero"><span>nothing yet</span></li>`}</ul>` : ''}</div>`; };
  /* I4 (v3.2) · toolbar: a page's own controls on one line under its title. Views on the left, filters and actions on the right.
     It wraps by group, never inside a group: under 600 px the views take the first line, filters and actions the second.
     toolbar({ label, views, filters, actions }): each is raw(HTML of kit controls) */
  const toolbar = ({ label, views = '', filters = '', actions = '' }) => `<div class="tbar" role="group" aria-label="${esc(label)}">${views ? `<div class="tbar-g tbar-views">${esc(views)}</div>` : ''}${filters ? `<div class="tbar-g tbar-filters">${esc(filters)}</div>` : ''}${actions ? `<div class="tbar-g tbar-acts">${esc(actions)}</div>` : ''}</div>`;
  /* I5 (v3.2) · a label that collapses to its icon. One rule for every page: under 600 px a secondary button that has an icon and is
     marked .to-ic shows the icon alone, in a square as tall as the button. It keeps its name (aria-label). A primary or danger
     button, and a button without an icon, always keeps its words.
     v3.2.6.1 (item 7, #849, j3w1 D92): a tooltip only for an icon-only button, or where its text differs from the visible label
     (case and spacing folded). A .to-ic button shows its label, so it has none; the send icon alone keeps its tooltip.
     btnIc({ icon, label, cls, attrs }) */
  // I5 addition (C-D37, refined by C-R3): these actions always keep their word, at every width: approve, confirm, Stop, anything
  // that moves money, anything that cannot be undone, and anything that speaks for j3w1.
  // Without `to` a send keeps its word.
  const KEEP_WORD = /\b(approve|accept|confirm|stop|resume|pay|pays|refund|transfer|charge|buy|order|sign|delete|remove|discard|revert|restore|hold)\b/i;
  const SEND_WORD = /\b(send|sends|reply|post|publish|answer)\b/i, SEND_QUIET = ['agent'];
  /* btnIc({ icon, label, cls, attrs, to }): a secondary action whose word gives way to its icon under 600 px. A keep-word action
     comes back as a plain worded button. A send comes back worded too, unless `to` names a receiver that is not a person
     ('agent'): then it is the icon alone at every width, named and with its tooltip, and may be the
     filled primary (cls: 'pri'). */
  const tipFold = s => String(s ?? '').toLowerCase().replace(/\s+/g, ' ').trim();
  const tipAttr = (text, visible = '') => !tipFold(visible) || tipFold(text) !== tipFold(visible) ? ` data-tip="${esc(text)}"` : '';
  const btnIc = ({ icon, label, cls = '', attrs = '', to = '' }) => KEEP_WORD.test(label) || (SEND_WORD.test(label) && !SEND_QUIET.includes(to))
    ? `<button type="button" class="btn${cls ? ' ' + esc(cls) : ''}" data-keep-word${to ? ` data-send-to="${esc(to)}"` : ''}${at(attrs)}>${ic(icon, 'ic-sm')}<span>${esc(label)}</span></button>`
    : SEND_WORD.test(label) ? `<button type="button" class="btn ibtn${cls ? ' ' + esc(cls) : ''}" aria-label="${esc(label)}"${tipAttr(label)} data-send-to="${esc(to)}"${at(attrs)}>${ic(icon, 'ic-sm')}</button>`
    : `<button type="button" class="btn to-ic${cls ? ' ' + esc(cls) : ''}" aria-label="${esc(label)}"${tipAttr(label, label)}${at(attrs)}>${ic(icon, 'ic-sm')}<span class="lbl">${esc(label)}</span></button>`;

  /* v3.2.14 (D99 · theme ✔19, ★29) · copy action: green ✓ (#82d9a0) for 1.5 s on success with tooltip "Copied" and hidden
     polite live region; red ✕ (#f07178) + text selection on failure; never sets visible "Copied" text or shifts button size. */
  const COPY_ACTIVE = new Set();
  const copyLive = (doc = document) => {
    let el = doc.querySelector('[data-copy-live]');
    if (!el && doc.body) {
      el = doc.createElement('span');
      el.className = 'vh';
      el.setAttribute('role', 'status');
      el.setAttribute('aria-live', 'polite');
      el.setAttribute('aria-atomic', 'true');
      el.setAttribute('data-copy-live', '');
      doc.body.append(el);
    }
    return el;
  };
  const copyRestore = btn => {
    const st = btn._copyState;
    if (!st) return;
    if (st.timer) { clearTimeout(st.timer); st.timer = 0; }
    COPY_ACTIVE.delete(btn);
    btn.removeAttribute('data-copied');
    btn.removeAttribute('data-copy-failed');
    if (st.use && st.origHref) st.use.setAttribute('href', st.origHref);
    if (st.svg) { st.svg.classList.remove('copy-ic-ok', 'copy-ic-fail'); }
    if (st.origTip != null) btn.setAttribute('data-tip', st.origTip);
    else btn.removeAttribute('data-tip');
  };
  const copySelectSource = el => {
    if (!el) return;
    if (el.matches && el.matches('input, textarea') && typeof el.select === 'function') { el.focus({ preventScroll: true }); el.select(); return; }
    const sel = window.getSelection && window.getSelection();
    if (!sel) return;
    const range = document.createRange();
    range.selectNodeContents(el);
    sel.removeAllRanges();
    sel.addRange(range);
  };
  const copyBtn = ({ label = 'Copy', text = '', icon = 'copy', cls = 'sm', iconOnly = false, tip = '', source = '', attrs = '' } = {}) => {
    const icCls = cls.split(/\s+/).includes('sm') ? 'ic-xs' : 'ic-sm';
    const dText = text ? ` data-copy-text="${esc(text)}"` : '', dSrc = source ? ` data-copy-source="${esc(source)}"` : '';
    return iconOnly
      ? `<button type="button" class="btn ibtn${cls ? ' ' + esc(cls) : ''}" data-copy${dText}${dSrc} aria-label="${esc(label)}"${tipAttr(tip || label)}${at(attrs)}>${ic(icon, icCls)}</button>`
      : `<button type="button" class="btn${cls ? ' ' + esc(cls) : ''}" data-copy${dText}${dSrc}${tip ? tipAttr(tip, label) : ''} aria-label="${esc(label)}"${at(attrs)}>${ic(icon, icCls)}<span>${esc(label)}</span></button>`;
  };
  function copyFeedback(btn, ok, opts = {}) {
    if (!btn) return;
    const doc = btn.ownerDocument || document;
    const svg = btn.querySelector('svg.ic'), use = svg && svg.querySelector('use');
    if (!btn._copyState) {
      btn._copyState = { svg, use, origHref: use ? use.getAttribute('href') : '', origTip: btn.hasAttribute('data-tip') ? btn.getAttribute('data-tip') : null, timer: 0 };
    }
    const st = btn._copyState;
    if (st.timer) { clearTimeout(st.timer); st.timer = 0; }
    const live = opts.liveEl || copyLive(doc);
    if (ok) {
      btn.setAttribute('data-copied', '');
      btn.removeAttribute('data-copy-failed');
      if (use) use.setAttribute('href', '#ic-check');
      if (svg) { svg.classList.add('copy-ic-ok'); svg.classList.remove('copy-ic-fail'); }
      btn.setAttribute('data-tip', 'Copied');
      if (live) { live.textContent = ''; live.textContent = 'Copied'; }
    } else {
      btn.removeAttribute('data-copied');
      btn.setAttribute('data-copy-failed', '');
      if (use) use.setAttribute('href', '#ic-close');
      if (svg) { svg.classList.remove('copy-ic-ok'); svg.classList.add('copy-ic-fail'); }
      if (st.origTip != null) btn.setAttribute('data-tip', st.origTip);
      else btn.removeAttribute('data-tip');
      const src = opts.sourceEl || (btn.dataset.copySource && doc.getElementById(btn.dataset.copySource)) || (btn.closest('.part-cmd-box, [data-part="cmd"], .copy-wrap')?.querySelector('code, pre, input, textarea'));
      copySelectSource(src);
      if (live) { live.textContent = ''; live.textContent = 'Copy failed: select the text and copy it'; }
    }
    COPY_ACTIVE.add(btn);
    const dur = opts.duration ?? 1500;
    if (dur > 0 && !doc.hidden) {
      st.timer = setTimeout(() => copyRestore(btn), dur);
    }
  }
  async function copyRun(btn, text, opts = {}) {
    const val = text != null ? String(text) : (btn?.dataset.copyText || (opts.sourceEl?.value ?? opts.sourceEl?.textContent ?? btn?.closest('.part-cmd-box, [data-part="cmd"], .copy-wrap')?.querySelector('code, pre, input, textarea')?.textContent) || '');
    try {
      if (!navigator.clipboard || typeof navigator.clipboard.writeText !== 'function') throw new Error('no clipboard');
      await navigator.clipboard.writeText(val);
      copyFeedback(btn, true, opts);
      return true;
    } catch {
      copyFeedback(btn, false, opts);
      return false;
    }
  }

  /* #970 · Theme ★98. The page and nested scroll areas keep their native scroll
     positions. Only the controls over the gutter are drawn by the kit. */
  const SA_SEL = '[data-j3-scroll="overlay"], .t-scroll, .am-sheet, .qf-list, .rt-pre, .tbl-wrap, .browser-drawer, .browser-menu, .panel-evidence-tree, .panel-evidence-text, .j3-scroll-x';
  const SA_ACTIVE = new Set();
  const SA_MAP = new WeakMap();
  const SA_GUTTER = 12;
  let saListening = false;
  const scrollArea = ({ id = '', label = 'Scrollable region', axis = 'both', cls = '', attrs = '', viewAttrs = '', body = '' } = {}) => {
    const axCls = axis === 'x' ? ' j3-scroll-x' : '';
    return `<div class="j3-sa${cls ? ' ' + esc(cls) : ''}" data-j3-sa${id ? ` id="${esc(id)}"` : ''}${at(attrs)}><div class="j3-sa-view t-scroll${axCls}" data-j3-scroll="overlay" tabindex="0" role="region" aria-label="${esc(label)}"${at(viewAttrs)}>${esc(body)}</div></div>`;
  };
  function saAttach(el) {
    if (!el?.isConnected || ['INPUT', 'SELECT'].includes(el.tagName)) return;
    const existing = SA_MAP.get(el);
    if (existing) { existing.refresh(); return existing; }
    const doc = el.ownerDocument;
    const page = el === doc.scrollingElement;
    const host = page ? doc.body : el.parentElement;
    if (!host || (!page && host === doc.documentElement)) return;
    const scrollable = value => value === 'auto' || value === 'scroll';
    if (!page && (!el.matches || !el.matches(SA_SEL))) {
      if (el.scrollHeight <= el.clientHeight + 1 && el.scrollWidth <= el.clientWidth + 1) return;
      const style = getComputedStyle(el);
      if (!scrollable(style.overflowY) && !scrollable(style.overflowX)) return;
    }
    el.setAttribute('data-j3-scroll', 'overlay');
    if (!page && getComputedStyle(host).position === 'static') host.style.position = 'relative';
    const rails = doc.createElement('div');
    rails.className = page ? 'j3-sa-rails is-page' : 'j3-sa-rails';
    rails.setAttribute('aria-hidden', 'true');
    const mkRail = (cls, axis, rotations) => {
      const rail = doc.createElement('div');
      rail.className = `j3-sa-rail ${cls}`;
      rail.hidden = true;
      const thumb = doc.createElement('div');
      thumb.className = 'j3-sa-thumb';
      const arrows = rotations.map(rotation => {
        const arrow = doc.createElement('span');
        arrow.className = 'j3-sa-arrow';
        const icon = doc.createElementNS(SVG_NS, 'svg');
        icon.setAttribute('viewBox', '0 0 11 9');
        const path = doc.createElementNS(SVG_NS, 'path');
        path.setAttribute('d', 'M.8 7.7 5.5 1l4.7 6.7Z');
        if (rotation) path.setAttribute('transform', `rotate(${rotation} 5.5 4.5)`);
        icon.append(path);
        arrow.append(icon);
        return arrow;
      });
      rail.append(arrows[0], thumb, arrows[1]);
      rails.append(rail);
      return {rail, thumb, arrows, axis, timer: 0, travel: 0, max: 0, inset: 0, length: 0, drag: false};
    };
    const v = mkRail('is-v', 'scrollTop', [0, 180]);
    const h = mkRail('is-h', 'scrollLeft', [-90, 90]);
    const axes = [v, h];
    if (page) host.append(rails);
    else el.after(rails);
    const surface = page ? doc : el;
    const win = doc.defaultView;
    let inside = false, focused = false, raf = 0, scale = 1;
    const clear = ax => { clearTimeout(ax.timer); ax.timer = 0; };
    const expanded = ax => ax.rail.classList.contains('is-hover');
    const hide = () => {
      inside = focused = false;
      for (const ax of axes) {
        clear(ax);
        ax.rail.classList.remove('is-shown', 'is-hover', 'is-drag');
        ax.drag = false;
      }
    };
    const sync = () => {
      if (!el.isConnected || (!page && el.parentElement !== host)) {
        hide();
        rails.remove();
        observer?.disconnect();
        SA_ACTIVE.delete(state);
        SA_MAP.delete(el);
        listeners.abort();
        return;
      }
      if (!rails.isConnected) {
        if (page) host.append(rails);
        else el.after(rails);
      }
      const width = el.clientWidth, height = el.clientHeight;
      if (!page) {
        const er = el.getBoundingClientRect(), hr = host.getBoundingClientRect();
        scale = hr.width / host.offsetWidth || 1;
        rails.style.left = ((er.left - hr.left) / scale + el.clientLeft - host.clientLeft + host.scrollLeft) + 'px';
        rails.style.top = ((er.top - hr.top) / scale + el.clientTop - host.clientTop + host.scrollTop) + 'px';
        rails.style.width = width + 'px';
        rails.style.height = height + 'px';
      }
      const style = getComputedStyle(el);
      const canV = (page ? !['hidden', 'clip'].includes(style.overflowY) : scrollable(style.overflowY))
        && el.scrollHeight > height + 1;
      const canH = (page ? !['hidden', 'clip'].includes(style.overflowX) : scrollable(style.overflowX))
        && el.scrollWidth > width + 1;
      rails.classList.toggle('is-both', canV && canH);
      for (const ax of axes) {
        const vertical = ax === v;
        ax.rail.hidden = !(vertical ? canV : canH);
        if (ax.rail.hidden) continue;
        const size = vertical ? height : width;
        const total = vertical ? el.scrollHeight : el.scrollWidth;
        const small = height < 160 || size < 160;
        ax.rail.classList.toggle('is-small', small);
        ax.inset = small ? 4 : 16;
        const track = Math.max(0, size - (canV && canH ? SA_GUTTER : 0) - 2 * ax.inset);
        ax.length = Math.min(track, Math.max(24, track * size / total));
        ax.travel = track - ax.length;
        ax.max = total - size;
        const rtl = !vertical && style.direction === 'rtl';
        ax.start = rtl ? -ax.max : 0;
        const offset = Math.max(0, Math.min(ax.max, el[ax.axis] - ax.start));
        ax.thumb.style[vertical ? 'height' : 'width'] = ax.length + 'px';
        ax.thumb.style[vertical ? 'top' : 'left'] = (ax.inset + ax.travel * offset / ax.max) + 'px';
      }
    };
    const refresh = () => {
      if (!raf) raf = requestAnimationFrame(() => { raf = 0; sync(); });
    };
    const show = ax => {
      if (ax.rail.hidden) return;
      clear(ax);
      ax.rail.classList.add('is-shown');
      if (!inside && !focused && !ax.drag && !expanded(ax)) {
        ax.timer = setTimeout(() => { ax.timer = 0; ax.rail.classList.remove('is-shown'); }, 1000);
      }
    };
    const leave = e => {
      if (e.relatedTarget && (el.contains(e.relatedTarget) || rails.contains(e.relatedTarget))) return;
      inside = false;
      for (const ax of axes) { ax.rail.classList.remove('is-hover'); show(ax); }
    };
    const pointer = e => {
      if (e.pointerType === 'touch') return;
      if (!inside) sync();
      inside = true;
      for (const ax of axes) {
        const box = ax.rail.getBoundingClientRect();
        ax.rail.classList.toggle('is-hover', !ax.rail.hidden &&
          e.clientX >= box.left && e.clientX < box.right && e.clientY >= box.top && e.clientY < box.bottom);
        show(ax);
      }
    };
    const listeners = new AbortController();
    const on = (target, name, fn, options) => target.addEventListener(name, fn, {...options, signal: listeners.signal});
    let lastTop = el.scrollTop, lastLeft = el.scrollLeft;
    on(surface, 'scroll', () => {
      sync();
      if (el.scrollTop !== lastTop) show(v);
      if (el.scrollLeft !== lastLeft) show(h);
      lastTop = el.scrollTop;
      lastLeft = el.scrollLeft;
    }, {passive: true});
    on(surface, 'pointermove', pointer, {passive: true});
    on(page ? doc.documentElement : el, 'pointerleave', leave);
    on(surface, 'focusin', e => {
      if (!e.target.matches(':focus-visible')) return;
      focused = true;
      sync();
      axes.forEach(show);
    });
    on(surface, 'focusout', e => {
      if (e.relatedTarget?.matches?.(':focus-visible') && el.contains(e.relatedTarget)) return;
      if (focused) { focused = false; axes.forEach(show); }
    });
    on(rails, 'pointermove', pointer, {passive: true});
    on(rails, 'pointerleave', leave);
    for (const ax of axes) {
      const vertical = ax === v;
      const coordinate = e => vertical ? e.clientY : e.clientX;
      let origin = 0, start = 0;
      on(ax.rail, 'pointerdown', e => {
        if (e.button !== 0 || e.pointerType === 'touch') return;
        e.preventDefault();
        if (ax.arrows.includes(e.target)) {
          el[ax.axis] += e.target === ax.arrows[0] ? -26 : 26;
        } else if (e.target === ax.thumb) {
          origin = coordinate(e);
          start = el[ax.axis];
          ax.drag = true;
          ax.rail.classList.add('is-drag');
          ax.thumb.setPointerCapture(e.pointerId);
        } else {
          const box = ax.rail.getBoundingClientRect();
          const position = (coordinate(e) - (vertical ? box.top : box.left)) / scale;
          const ratio = (position - ax.inset - ax.length / 2) / Math.max(1, ax.travel);
          el[ax.axis] = ax.start + ax.max * Math.max(0, Math.min(1, ratio));
        }
      });
      on(ax.thumb, 'pointermove', e => {
        if (ax.drag && ax.travel > 0) el[ax.axis] = start + (coordinate(e) - origin) * ax.max / (scale * ax.travel);
      });
      on(ax.thumb, 'lostpointercapture', () => {
        ax.drag = false;
        ax.rail.classList.remove('is-drag');
        show(ax);
      });
    }
    on(rails, 'wheel', e => {
      const factor = e.deltaMode === 1 ? 26 : e.deltaMode === 2 ? el.clientHeight : 1;
      const top = el.scrollTop, left = el.scrollLeft;
      el.scrollTop += e.deltaY * factor;
      el.scrollLeft += e.deltaX * factor;
      if (el.scrollTop !== top || el.scrollLeft !== left) e.preventDefault();
    }, {passive: false});
    const observer = typeof ResizeObserver === 'function' ? new ResizeObserver(refresh) : null;
    observer?.observe(page ? host : el);
    if (page) on(win, 'resize', refresh);
    const state = {refresh, hide, flash: () => axes.forEach(show)};
    SA_MAP.set(el, state);
    SA_ACTIVE.add(state);
    sync();
    return state;
  }
  function scrollMount(root = document, scan = false) {
    if (!root || typeof document.createElement !== 'function') return;
    if (!saListening && document.scrollingElement) {
      saListening = true;
      saAttach(document.scrollingElement);
      // A scrollable region may first appear on an action or after a layout change.
      document.addEventListener('scroll', e => {
        if (!SA_MAP.has(e.target) && e.target.nodeType === 1) saAttach(e.target)?.flash();
      }, {capture: true, passive: true});
      const attachAncestors = e => {
        if (e.pointerType === 'touch') return;
        for (let node = e.target; node && node !== document.scrollingElement; node = node.parentElement) {
          if (!SA_MAP.has(node)) saAttach(node);
        }
      };
      document.addEventListener('pointerover', attachAncestors, {capture: true, passive: true});
      document.addEventListener('focusin', attachAncestors, {capture: true});
      window.addEventListener('blur', () => { for (const st of SA_ACTIVE) st.hide(); });
      document.addEventListener('visibilitychange', () => {
        if (!document.hidden) return;
        for (const st of SA_ACTIVE) st.hide();
        for (const b of [...COPY_ACTIVE]) copyRestore(b);
      });
    }
    if (root.matches?.(SA_SEL)) saAttach(root);
    if (scan && root.nodeType === 1 && !SA_MAP.has(root)) saAttach(root);
    for (const el of root.querySelectorAll?.(scan ? '*' : SA_SEL) || []) saAttach(el);
  }
  /* I10 (v3.2) · money direction (C-D38). money(n, { dir, cur }): an amount with its sign, in the direction's colour; dir is
     'in' | 'out' (default: the sign of n), n = 0 has neither. The sign is text (+ or −) and the direction is said to a screen
     reader. moneyBars({ label, rows: [{ name, in, out }], cur }): one row per period, money out to the left of the axis and
     money in to the right, each bar with its amount; the two directions use the money colours, never chart series 1 and 2. */
  const NUM = new Intl.NumberFormat('en'), MONEY_NUM = new Intl.NumberFormat('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const moneyFmt = (n, cur = '¥') => `${esc(cur)}${MONEY_NUM.format(Math.abs(n))}`;
  const money = (n, { dir = n > 0 ? 'in' : n < 0 ? 'out' : '', cur = '¥', tint = false } = {}) => `<span class="money${dir ? ' m-' + esc(dir) : ''}${tint ? ' tint' : ''}"${dir ? ` data-money="${esc(dir)}"` : ''}>${dir ? `<span class="money-s" aria-hidden="true">${dir === 'in' ? '+' : '−'}</span><span class="vh">money ${esc(dir)} </span>` : ''}<span class="money-n">${moneyFmt(n, cur)}</span></span>`;
  const moneyBars = ({ label, rows, cur = '¥' }) => { const max = Math.max(1, ...rows.flatMap(r => [r.in || 0, r.out || 0])), tin = rows.reduce((a, r) => a + (r.in || 0), 0), tout = rows.reduce((a, r) => a + (r.out || 0), 0);
    const row = (name, o, i, bars, cls = '') => `<div class="mb-row${cls}" role="row"><span class="mb-n" role="rowheader">${esc(name)}</span><span class="mb-v out" role="cell">${money(-o, { dir: o ? 'out' : '', cur })}</span><span class="mb-bar out" aria-hidden="true">${bars ? `<i class="mbar m-out" style="width:${(o / max * 100).toFixed(2)}%"></i>` : ''}</span><span class="mb-bar in" aria-hidden="true">${bars ? `<i class="mbar m-in" style="width:${(i / max * 100).toFixed(2)}%"></i>` : ''}</span><span class="mb-v in" role="cell">${money(i, { dir: i ? 'in' : '', cur })}</span></div>`;
    return `<div class="mbars" data-mbars><div class="mbars-key" aria-hidden="true"><span><i class="ch-sw m-out"></i>− out</span><span><i class="ch-sw m-in"></i>+ in</span></div>
      <div class="mbars-g" role="table" aria-label="${esc(label)}"><div class="mb-row vh-row" role="row"><span role="columnheader" class="vh">Period</span><span role="columnheader" class="vh">Money out</span><span role="columnheader" class="vh">Money in</span></div>${rows.map(r => row(r.name, r.out || 0, r.in || 0, true)).join('')}${row('Total', tout, tin, false, ' total')}</div></div>`; };
  // a row is listRow options, or raw(a row a page drew itself)
  const listRows = (label, rows) => `<ul class="lrow-list" aria-label="${esc(label)}">${rows.map(r => `<li>${typeof r === 'string' || r instanceof Html ? esc(r) : listRow(r)}</li>`).join('')}</ul>`;
  // G2 · image thumbnail button. alt says what the picture shows. The button is named "Open larger: <alt>" and its picture has an
  // empty alt, so the words are read once; the large picture in the lightbox carries the same alt. full: the larger file, if another.
  const thumb = ({ src, alt, full = '', ratio = '', cls = '', open = false, meta = '', state = '' }) => `<button type="button" class="thumb${ratio ? ' r-' + esc(ratio) : ''}${cls ? ' ' + esc(cls) : ''}${state ? ' is-' + esc(state) : ''}" data-thumb aria-haspopup="dialog" aria-expanded="${open ? 'true' : 'false'}" aria-label="Open larger: ${esc(alt)}" data-alt="${esc(alt)}"${full ? ` data-full="${url(full, true)}"` : ''}${meta ? ` data-meta="${esc(meta)}"` : ''}><img src="${url(src, true)}" alt="" decoding="async"><span class="thumb-z" aria-hidden="true">${ic('zoom', 'ic-xs')}</span></button>`;
  const lightbox = ({ src, alt, meta = '' }) => `<div class="lightbox-scrim" data-lightbox><div class="scrim" data-lightbox-close></div><div class="dlg lightbox" role="dialog" aria-modal="true" aria-label="${esc(alt)}"><div class="lightbox-hd"><h3>${esc(alt)}</h3><button type="button" class="btn ghost ibtn" data-lightbox-close aria-label="Close the picture">${ic('close', 'ic-sm')}</button></div><div class="lightbox-img"><img src="${url(src, true)}" alt="${esc(alt)}"></div>${meta ? `<div class="lightbox-ft"><span>${esc(meta)}</span><span>Esc closes</span></div>` : ''}</div></div>`;
  // G3 · two-handle range. Two native sliders on one track: arrows move a handle one step, Page Up and Page Down ten, Home and End
  // to its limit. The handles never cross: "from" stops one step under "to". fmt writes the values (default "20–45 s").
  const range2Text = (lo, hi, unit) => `${lo}–${hi}${unit ? ' ' + unit : ''}`;   // text: the caller escapes it or sets it as textContent
  const range2 = ({ id, label, min = 0, max = 100, step = 1, lo, hi, unit = '', disabled = false }) => {
    id = esc(id); min = +min; max = +max; step = +step; lo = +lo; hi = +hi;
    const pc = v => +((v - min) / (max - min) * 100).toFixed(3), inp = (k, v, word) => `<input type="range" class="rng2-${k}" id="${id}-${k}" min="${min}" max="${max}" step="${step}" value="${v}" aria-label="${esc(label)}, ${word}" aria-valuetext="${v}${unit ? ' ' + esc(unit) : ''}"${disabled ? ' disabled' : ''}>`;
    return `<div class="rng2${disabled ? ' is-disabled' : ''}" role="group" aria-labelledby="${id}-l" data-rng2 data-unit="${esc(unit)}" style="--lo:${pc(lo)};--hi:${pc(hi)}"><span class="rng2-lbl" id="${id}-l">${esc(label)}</span><span class="rng2-track"><span class="rng2-fill" aria-hidden="true"></span>${inp('lo', lo, 'from')}${inp('hi', hi, 'to')}</span><output class="rng2-out" for="${id}-lo ${id}-hi">${esc(range2Text(lo, hi, unit))}</output></div>`;
  };
  function range2Sync(root, moved) {
    const lo = root.querySelector('.rng2-lo'), hi = root.querySelector('.rng2-hi'), min = +lo.min, max = +lo.max, step = +lo.step || 1, unit = root.dataset.unit || '';
    if (moved === lo && +lo.value > +hi.value - step) lo.value = +hi.value - step;
    if (moved === hi && +hi.value < +lo.value + step) hi.value = +lo.value + step;
    const pc = v => (v - min) / (max - min) * 100;
    root.style.setProperty('--lo', pc(+lo.value).toFixed(3)); root.style.setProperty('--hi', pc(+hi.value).toFixed(3));
    for (const i of [lo, hi]) { i.setAttribute('aria-valuetext', `${i.value}${unit ? ' ' + unit : ''}`); i.classList.toggle('is-top', i === moved); }
    root.querySelector('.rng2-out').textContent = range2Text(lo.value, hi.value, unit);
  }
  // G4 · multi-line document editor. It grows with its text (CSS field-sizing, with a script fallback). max: a limit shows the
  // count; over the limit is the error state, the text is never cut. readonly keeps the text selectable.
  const docCount = (n, max) => `${NUM.format(n)} / ${NUM.format(max)}`;
  const docEditor = ({ id, label, value = '', max = 0, readonly = false, invalid = '', help = '', placeholder = '', state = '' }) => {
    value = String(value ?? ''); id = esc(id); max = +max || 0;
    const n = [...value].length, over = max && n > max, err = invalid || (over ? `${NUM.format(n - max)} over the limit.` : '');
    return `<div class="fld doc-ed${readonly ? ' is-readonly' : ''}${err ? ' is-invalid' : ''}${max && !over && n >= max * 0.9 ? ' is-near' : ''}" data-doc-ed${max ? ` data-max="${max}"` : ''} data-help="${esc(help)}"><label for="${id}"><span>${esc(label)}</span>${readonly ? `<span class="doc-ro">${ic('lock', 'ic-xs')}<span>read-only</span></span>` : ''}</label><textarea class="inp doc-ta${state ? ' is-' + esc(state) : ''}" id="${id}" rows="3" aria-describedby="${id}-ft"${readonly ? ' readonly' : ''}${err ? ' aria-invalid="true"' : ''}${placeholder ? ` placeholder="${esc(placeholder)}"` : ''}>${esc(value)}</textarea><div class="doc-ed-ft" id="${id}-ft"><span class="fld-msg doc-msg" data-doc-msg>${err ? `${sg('danger')}<span>${esc(err)}</span>` : esc(help)}</span>${max ? `<span class="doc-cnt" data-doc-cnt>${docCount(n, max)}</span>` : ''}</div></div>`;
  };
  function docEdSync(root) {
    const ta = root.querySelector('.doc-ta'), max = +root.dataset.max || 0, n = [...ta.value].length, over = max && n > max;
    if (!(typeof CSS !== 'undefined' && CSS.supports && CSS.supports('field-sizing', 'content'))) { ta.style.height = 'auto'; ta.style.height = ta.scrollHeight + 2 + 'px'; }
    if (!max) return;
    root.classList.toggle('is-invalid', !!over); root.classList.toggle('is-near', !over && n >= max * 0.9);
    if (over) ta.setAttribute('aria-invalid', 'true'); else ta.removeAttribute('aria-invalid');
    root.querySelector('[data-doc-cnt]').textContent = docCount(n, max);
    const msg = root.querySelector('[data-doc-msg]'); msg.replaceChildren();
    if (over) { const i = document.createElement('i'), s = document.createElement('span'); i.className = `sg t-${toneCls('danger')} g-${sgName('danger')}`; i.setAttribute('aria-hidden', 'true'); s.textContent = `${NUM.format(n - max)} over the limit.`; msg.append(i, s); }
    else msg.textContent = root.dataset.help || '';
  }
  // the three behaviours, wired once on a root (the document, or one page). A lightbox opens inside the nearest [data-lightbox-host]
  // (in this deck: the frame's page), or in the body; Esc, the ✕ and the dark area close it and focus returns to the thumbnail.
  /* v3.2 · I1 · wrapping single choice. One answer out of a few, with the look of the segmented control and the semantics of a
     radio group: role="radiogroup", each option role="radio" with aria-checked, one tab stop, arrow keys move and choose.
     When the options do not fit one line they wrap onto the next, joined to the row above; an option keeps the width of its words
     (D19). Never chips with aria-pressed: those say "several may be on".
     choice({ label, options: ['A', …] | [{ v, label, disabled }], value, disabled, state }) */
  const choice = ({ label, options, value = null, disabled = false, id = '', cls = '', state = '' }) => { const opts = options.map(o => typeof o === 'string' ? { v: o, label: o } : o), stop = opts.some(o => o.v === value && !o.disabled) ? value : (opts.find(o => !o.disabled) || {}).v;
    return `<div class="seg wrap${cls ? ' ' + esc(cls) : ''}" role="radiogroup" aria-label="${esc(label)}" data-choice${id ? ` id="${esc(id)}"` : ''}${disabled ? ' aria-disabled="true"' : ''}>${opts.map(o => `<button type="button" role="radio" aria-checked="${o.v === value}" data-v="${esc(o.v)}" tabindex="${!disabled && o.v === stop ? 0 : -1}"${disabled || o.disabled ? ' disabled' : ''}${state && o.v === (state.v ?? value) ? ` class="is-${esc(state.is || state)}"` : ''}><i class="ck" aria-hidden="true">✓</i><span>${esc(o.label)}</span></button>`).join('')}</div>`; };
  // choose one option: the others are unchecked and leave the tab order; returns the chosen value
  const choicePick = (group, btn) => { if (!btn || btn.disabled || group.getAttribute('aria-disabled') === 'true') return null; for (const b of group.querySelectorAll('[role="radio"]')) { const on = b === btn; b.setAttribute('aria-checked', String(on)); b.tabIndex = on ? 0 : -1; } group.dispatchEvent(new CustomEvent('choice', { bubbles: true, detail: { value: btn.dataset.v } })); return btn.dataset.v; };
  /* v3.2.9 (C-D46) · balanced wrapping for .seg.wrap: when options fit one row they stay inline; otherwise rows differ by at most
     one option, never leaving one option alone unless every row holds one (3 -> 1+1+1, 4 -> 2+2, 5 -> 3+2, 6 -> 3+3), and options
     within each row have equal width via CSS Grid spans (no wrapper elements, keeping :scope > button). */
  const _gcd = (a, b) => b ? _gcd(b, a % b) : a;
  const _lcm = (a, b) => (a * b) / _gcd(a, b);
  function choiceBalance(g) {
    const btns = [...g.querySelectorAll(':scope > button')];
    const N = btns.length, par = g.parentElement;
    if (!N || !par || !g.getClientRects().length) return;
    const vp = g.closest('.vp'), z = vp ? (vp.getBoundingClientRect().width / (vp.offsetWidth || 1) || 1) : 1;
    // clear balanced grid to measure natural single-row widths and g's own available inline size
    g.classList.remove('is-balanced', 'is-tight'); g.style.removeProperty('--seg-cols');
    for (const b of btns) b.style.gridColumn = '';
    const gW = g.getBoundingClientRect().width / z;
    const pcs = getComputedStyle(par);
    const parW = par.clientWidth - (parseFloat(pcs.paddingLeft) || 0) - (parseFloat(pcs.paddingRight) || 0);
    const avail = parW > 0 ? Math.min(gW, parW) : gW;
    if (avail <= 0) return;
    const ws = btns.map(b => b.getBoundingClientRect().width / z);
    const sumW = ws.reduce((a, w) => a + w, 0) - Math.max(0, N - 1);
    if (N <= 1 || sumW <= avail + 1) return;
    let pickR = N;
    for (let R = 2; R <= N; R++) {
      const lo = Math.floor(N / R), hi = Math.ceil(N / R), rem = N % R;
      if (R < N && lo < 2) continue;   // C-D46: never leave a single option alone unless every row holds one
      let ok = true, idx = 0;
      for (let r = 0; r < R; r++) {
        const len = r < rem ? hi : lo, cellW = (avail - 1) / len + 1;
        for (let k = 0; k < len; k++, idx++) if (ws[idx] > cellW + 0.5) { ok = false; break; }
        if (!ok) break;
      }
      if (ok) { pickR = R; break; }
    }
    const lo = Math.floor(N / pickR), hi = Math.ceil(N / pickR), rem = N % pickR;
    const cols = lo === hi ? hi : _lcm(hi, lo);
    g.classList.add('is-balanced');
    if (pickR === N && Math.max(...ws) > avail + 0.5) g.classList.add('is-tight');
    g.style.setProperty('--seg-cols', String(cols));
    let idx = 0;
    for (let r = 0; r < pickR; r++) {
      const len = r < rem ? hi : lo, span = cols / len;
      for (let k = 0; k < len; k++, idx++) btns[idx].style.gridColumn = span > 1 ? `span ${span}` : '';
    }
  }
  function choiceLayout(root = document) {
    const gs = root.matches && root.matches('.seg.wrap') ? [root] : [...root.querySelectorAll('.seg.wrap')];
    for (const g of gs) {
      choiceBalance(g);
      const par = g.parentElement;
      if (!par || g._choiceObs || typeof ResizeObserver !== 'function') continue;
      let q = 0; const again = () => { if (q) return; q = requestAnimationFrame(() => { q = 0; if (g.isConnected) { choiceBalance(g); const tv = g.closest('.vp[data-touch]'); if (tv && tv._hitCells) tv._hitCells(); } }); };
      g._choiceObs = new ResizeObserver(again); g._choiceObs.observe(par); g._choiceObs.observe(g);
    }
  }
  /* v3.2.5 (item 4, #789 R3) · "The waiting panel is capped at the timeline's height and scrolls inside itself; it never pushes the
     layout." A scroll region marked [data-wait-cap] inside a .wait-panel takes the room that the page's timeline panel
     ([data-tl-panel]) leaves after the waiting panel's own header and footer, so the whole waiting panel is at most as tall as the
     timeline. The timeline is read at its own height (the region is set to 0 first, so a timeline stretched beside the panel does
     not count) and a ResizeObserver keeps the cap equal as the page resizes. It never goes under WAIT_CAP_MIN. Safe to call again
     on markup drawn later: a region already bound is only measured again. */
  const WAIT_CAP_MIN = 120;
  function waitCap(root = document) {
    for (const reg of root.querySelectorAll('[data-wait-cap]')) {
      if (reg._waitCap) { reg._waitCap(); continue; }
      const scope = reg.closest('.vp') || reg.closest('.page') || document.body, tl = scope.querySelector('[data-tl-panel]'), panel = reg.closest('.wait-panel');
      if (!tl || !panel) continue;
      const fit = () => { const top = reg.scrollTop; reg.style.maxHeight = '0px'; const room = tl.offsetHeight - (panel.offsetHeight - reg.offsetHeight);
        reg.style.maxHeight = `${Math.max(WAIT_CAP_MIN, room)}px`; reg.scrollTop = top; };
      reg._waitCap = fit; fit();
      if (typeof ResizeObserver === 'function') new ResizeObserver(fit).observe(tl);
    }
  }
  /* v3.2.5 (item 6, D87) · hit cells. On touch (a [data-touch] root) every control keeps its compact drawn size and its hit area is
     44 × 44 px centred on it, unless a neighbour is nearer: then the two areas stop at the middle of the gap between their drawn
     boxes, so they meet and never overlap ("every tap reaches the control under the finger"). The page's edge ends a cell too.
     Fixed cells are never moved and others stop at them: packed rows (calendar days, list rows, options, menu items, file rows),
     a label that holds its field (the label takes the tap), a map node (its area is the engine's, amHitAreas) and a link inside a
     sentence (part of the text, its own box only). Areas in different layers (a popover over the page) do not meet.
     The result is written to the control as --hit-t, --hit-r, --hit-b and --hit-l: how far its area reaches past each side of its
     padding box (for a field: its clear borders). Without this helper the CSS default is the plain centred 44 px. The helper keeps
     itself current: a ResizeObserver and a MutationObserver on each root run it again, once per frame. */
  const HIT_PX = 44;
  const HIT_MOVE = ':is(a[href], button, summary, label.sw, label.cbx, [role="button"], [role="tab"]):not(.am3-n, .am-log-row, .t-date-day, .lrow, .data-row, .ft-row, .t-sel-opt, .menu-item), :is(input, textarea).inp:not(label .inp), .rng input, .t-date-input, .rng2-track, textarea.cmp-ta';
  const HIT_FIXED = '.am3-n, .t-date-day, .lrow, .data-row, .ft-row, .t-sel-opt, .menu-item, label:not(.sw, .cbx):has(input, textarea, select)';
  const HIT_LAYER = '.menu, .t-sel-list, .t-date-cal, .ver-pop, .dlg, .drw, .am-sheet, .tip, .kbd-mock, .scrim, .inbox';
  const HIT_FIELD = '.inp, .rng input, .t-date-input, .cmp-ta';
  // options that sit side by side in one control (a segmented choice, a split button, the date field's buttons) are a packed run:
  // each one's area is its own width, and only grows up and down
  const HIT_ROW = '.split > .btn, .seg > button, .t-date-clear, .t-date-btn';
  /* v3.2.5 (item 6, D87) · the touch areas of one screen, shared by the kit (hitCells) and the Agent Map engine (amHitAreas).
     items: { box: {x1,y1,x2,y2}, fixed, need: {x, y}, layer, el? }, in one coordinate space bounded by W × H. A fixed item (a row that
     fills its own cell) keeps its box as its area. Every other area is `need` long on each axis (44 px, or the box where it is larger),
     centred on its box and moved, never shrunk, to keep clear of its neighbours; where the room is shorter it fills its cell: up to
     the middle of the gap to the next control, the edge of a fixed row, or the bound. No two areas overlap, and a side that stops short
     of 44 px meets a neighbour's area. Writes item.hit. */
  function hitLayout(items, W, H) {
    for (const it of items) { it.lim = it.clip ? { ...it.clip } : { x1: 0, y1: 0, x2: W, y2: H }; if (it.fixed && !it.hit) it.hit = { ...it.box }; }
    const mov = items.filter(it => !it.fixed);
    // the area on one axis: `need` long, centred on the box, moved inside the limits; the whole room between them when it is shorter
    const fit = (b1, b2, lo, hi, need) => { if (hi - lo <= need) return [lo, hi]; const s = Math.min(Math.max((b1 + b2) / 2 - need / 2, Math.max(lo, b2 - need)), Math.min(hi - need, b1)); return [s, s + need]; };
    const place = it => { it.hit = it.hit || {}; [it.hit.x1, it.hit.x2] = fit(it.box.x1, it.box.x2, it.lim.x1, it.lim.x2, it.need.x); [it.hit.y1, it.hit.y2] = fit(it.box.y1, it.box.y2, it.lim.y1, it.lim.y2, it.need.y); };
    const meet = (a, b) => a.hit.x1 < b.hit.x2 - 0.01 && b.hit.x1 < a.hit.x2 - 0.01 && a.hit.y1 < b.hit.y2 - 0.01 && b.hit.y1 < a.hit.y2 - 0.01;
    const apart = (a, b) => a.layer === b.layer && !(a.fixed && b.fixed) && !(a.el && b.el && (a.el.contains(b.el) || b.el.contains(a.el)));
    mov.forEach(place);
    // two areas that overlap get a line between them, on the axis they are further apart on: the middle of the gap, or the edge of a
    // fixed row; each movable area keeps to its side. Limits only tighten, so a few rounds settle it.
    for (let round = 0; round < 6; round++) {
      let moved = false;
      for (let i = 0; i < items.length; i++) for (let j = i + 1; j < items.length; j++) {
        const a = items[i], b = items[j]; if (!apart(a, b) || !meet(a, b)) continue;
        const A = a.box, B = b.box; let gx = Math.max(B.x1 - A.x2, A.x1 - B.x2), gy = Math.max(B.y1 - A.y2, A.y1 - B.y2);
        // boxes that share a border (they overlap by a pixel or two) meet along it; any other overlap is a layout fault (rule V3)
        let shared = false;
        if (gx < 0 && gy < 0) { if (Math.min(-gx, -gy) > 2) continue; shared = true; if (-gx <= -gy) gx = 0; else gy = 0; }
        if (gx >= gy) { const [l, r] = A.x1 + A.x2 <= B.x1 + B.x2 ? [a, b] : [b, a], m = l.fixed ? l.hit.x2 : r.fixed ? r.hit.x1 : (l.box.x2 + r.box.x1) / 2;
          if (!l.fixed) l.lim.x2 = Math.min(l.lim.x2, shared ? m : Math.max(l.box.x2, m)); if (!r.fixed) r.lim.x1 = Math.max(r.lim.x1, shared ? m : Math.min(r.box.x1, m)); }
        else { const [t, u] = A.y1 + A.y2 <= B.y1 + B.y2 ? [a, b] : [b, a], m = t.fixed ? t.hit.y2 : u.fixed ? u.hit.y1 : (t.box.y2 + u.box.y1) / 2;
          if (!t.fixed) t.lim.y2 = Math.min(t.lim.y2, shared ? m : Math.max(t.box.y2, m)); if (!u.fixed) u.lim.y1 = Math.max(u.lim.y1, shared ? m : Math.min(u.box.y1, m)); }
        moved = true;
      }
      if (!moved) break;
      mov.forEach(place);
    }
    // a side that stops short of 44 px stops at a line it shares with a neighbour; if that neighbour's own area ends further off
    // (it had room on its other side), the side carries on to meet it, so the cell is filled and the two areas touch
    for (const it of mov) for (const ax of ['x', 'y']) {
      if (it.hit[ax + '2'] - it.hit[ax + '1'] >= it.need[ax] - 0.25) continue;   // it has its full size on this axis (a packed run's own width counts)
      const p = ax === 'x' ? 'y' : 'x', c = it.clip || { x1: 0, y1: 0, x2: W, y2: H };
      for (const side of [1, 2]) {
        const k = ax + side, edge = it.hit[k], bound = c[k]; if (side === 1 ? edge <= bound + 0.01 : edge >= bound - 0.01) continue;
        let near = side === 1 ? -Infinity : Infinity;
        for (const o of items) { if (o === it || !apart(it, o) || o.hit[p + '2'] <= it.hit[p + '1'] + 0.01 || o.hit[p + '1'] >= it.hit[p + '2'] - 0.01) continue;
          if (o.box[ax + '1'] < it.box[ax + '2'] - 0.5 && it.box[ax + '1'] < o.box[ax + '2'] - 0.5 && Math.min(o.hit[p + '2'], it.hit[p + '2']) - Math.max(o.hit[p + '1'], it.hit[p + '1']) <= 2.01) continue;
          // a neighbour on this side, or one whose area already reaches the side: the side meets it where it is
          if (side === 1 && o.hit[ax + '1'] < edge - 0.01) near = Math.max(near, Math.min(o.hit[ax + '2'], edge));
          if (side === 2 && o.hit[ax + '2'] > edge + 0.01) near = Math.min(near, Math.max(o.hit[ax + '1'], edge)); }
        if (Number.isFinite(near) && Math.abs(near - edge) <= HIT_PX) { it.hit[k] = near; continue; }
        // nothing within reach: the side grows by what the area still lacks, never past its clip or the next neighbour
        const lack = it.need[ax] - (it.hit[ax + '2'] - it.hit[ax + '1']); if (lack <= 0.01) continue;
        it.hit[k] = side === 1 ? Math.max(edge - lack, bound, near) : Math.min(edge + lack, bound, near);
      }
    }
    return items;
  }
  // v3.2.5 (item 6, D87): each control's touch area, worked out from where the controls really are. An area is 44 px on each
  // axis, centred on the control and moved, never shrunk, to keep clear of its neighbours; where there is less room than that it
  // fills its cell: up to the middle of the gap to the next control, the edge of a row that fills its own cell, or the page edge.
  // No two areas overlap. The numbers go to --hit-t/r/b/l (how far the area reaches past the padding box) for the CSS to draw.
  function hitCellsOf(vp) {
    const vr = vp.getBoundingClientRect(), z = vr.width / (vp.offsetWidth || vr.width || 1) || 1, W = vp.offsetWidth, H = vp.offsetHeight;
    const loc = r => ({ x1: (r.left - vr.left) / z, y1: (r.top - vr.top) / z, x2: (r.right - vr.left) / z, y2: (r.bottom - vr.top) / z });
    const items = [], clips = new Map();
    const clipOf = el => { const q = el.parentElement; if (!q || q === vp || !vp.contains(q)) return { x1: 0, y1: 0, x2: W, y2: H }; if (clips.has(q)) return clips.get(q);
      const up = clipOf(q), s = getComputedStyle(q); let c = up;
      if (s.overflowX !== 'visible' || s.overflowY !== 'visible') { const qr = loc(q.getBoundingClientRect()); c = { x1: Math.max(up.x1, qr.x1), y1: Math.max(up.y1, qr.y1), x2: Math.min(up.x2, qr.x2), y2: Math.min(up.y2, qr.y2) }; }
      clips.set(q, c); return c; };
    for (const el of vp.querySelectorAll(`${HIT_MOVE}, ${HIT_FIXED}`)) {
      if (!el.getClientRects().length || (el.checkVisibility && !el.checkVisibility({ checkVisibilityCSS: true }))) continue;
      const cs = getComputedStyle(el), r = loc(el.getBoundingClientRect()), field = el.matches(HIT_FIELD), bt = parseFloat(cs.borderTopWidth) || 0, bb = parseFloat(cs.borderBottomWidth) || 0;
      const inline = el.matches('a') && cs.display === 'inline', fixed = inline || el.matches(HIT_FIXED);
      // a field's drawn box is its padding box (its clear borders are the hit area); anything else is drawn to its border box
      // what a finger can reach: the part of the box inside every box that clips it (a scrolled list, the panned map); an area never
      // leaves that clip either
      const clip = clipOf(el), b0 = field ? { x1: r.x1, x2: r.x2, y1: r.y1 + bt, y2: r.y2 - bb } : r;
      const box = { x1: Math.max(b0.x1, clip.x1), y1: Math.max(b0.y1, clip.y1), x2: Math.min(b0.x2, clip.x2), y2: Math.min(b0.y2, clip.y2) };
      if (box.x2 - box.x1 < 0.5 || box.y2 - box.y1 < 0.5) continue;
      let hit = { ...box };
      // a map node's area is the engine's, in canvas px; the canvas is zoomed, so scale it to the page
      if (el.matches('.am3-n')) { const v = k => parseFloat(el.style.getPropertyValue(k)) || 0, zz = (r.x2 - r.x1) / (el.offsetWidth || 1) || 1; hit = { x1: box.x1 - v('--hit-l') * zz, x2: box.x2 + v('--hit-r') * zz, y1: box.y1 - v('--hit-t') * zz, y2: box.y2 + v('--hit-b') * zz }; }
      if (fixed) hit = { x1: Math.max(hit.x1, clip.x1), y1: Math.max(hit.y1, clip.y1), x2: Math.min(hit.x2, clip.x2), y2: Math.min(hit.y2, clip.y2) };
      items.push({ el, box: b0, clip, hit: fixed ? hit : null, fixed, inline, field, layer: el.closest(HIT_LAYER), cs, bt, bb, need: { x: field || el.matches(HIT_ROW) ? box.x2 - box.x1 : Math.max(HIT_PX, box.x2 - box.x1), y: Math.max(HIT_PX, box.y2 - box.y1) } });
    }
    hitLayout(items, W, H);
    const px = v => `${Math.max(0, v).toFixed(2)}px`;
    for (const it of items) {
      if (it.el.matches('.am3-n') || (it.fixed && !it.inline)) continue;
      const { el, box, hit, cs } = it, bl = it.field ? 0 : parseFloat(cs.borderLeftWidth) || 0, br = it.field ? 0 : parseFloat(cs.borderRightWidth) || 0, bt = it.field ? 0 : it.bt, bb = it.field ? 0 : it.bb;
      const v = it.inline ? { t: bt, r: br, b: bb, l: bl } : { t: box.y1 - hit.y1 + bt, r: hit.x2 - box.x2 + br, b: hit.y2 - box.y2 + bb, l: box.x1 - hit.x1 + bl };
      // a field draws its area as clear borders, and a border is drawn in whole pixels: its numbers are whole pixels too, so the
      // margins that hold it in place match the borders exactly (half a pixel at most against the area worked out above)
      for (const [k, n] of Object.entries(v)) el.style.setProperty(`--hit-${k}`, it.field ? `${Math.max(0, Math.round(n))}px` : px(n));
    }
    return items.length;
  }
  function hitCells(root = document) {
    const vps = root.matches && root.matches('[data-touch]') ? [root] : [...root.querySelectorAll('[data-touch]')];
    for (const vp of vps) {
      hitCellsOf(vp);
      if (vp._hitCells) continue;
      let q = 0; const again = () => { if (q) return; q = requestAnimationFrame(() => { q = 0; if (vp.isConnected && vp.matches('[data-touch]')) hitCellsOf(vp); }); };
      vp._hitCells = again;
      if (typeof ResizeObserver === 'function') new ResizeObserver(again).observe(vp);
      vp.addEventListener('scroll', again, { capture: true, passive: true });   // a list scrolled inside the screen moves its controls
      if (typeof MutationObserver === 'function') new MutationObserver(again).observe(vp, { childList: true, subtree: true, attributes: true, attributeFilter: ['hidden', 'open', 'aria-expanded'] });
    }
  }
  function utbStatusTips(root = document) {
    if (!root) return;
    const sel = '.utb-status > span, .mem-row .mn';
    const spans = root.matches && root.matches(sel) ? [root] : [...root.querySelectorAll(sel)];
    for (const sp of spans) {
      const cut = Boolean(sp.getClientRects().length && sp.scrollWidth > sp.clientWidth + 1 && getComputedStyle(sp).textOverflow === 'ellipsis');
      const tip = cut ? sp.textContent.trim() : '';
      if (tip) { if (sp.getAttribute('data-tip') !== tip) sp.setAttribute('data-tip', tip); }
      else sp.removeAttribute('data-tip');
    }
    if (typeof ResizeObserver === 'function') {
      const bars = root.matches && root.matches('.utb, [data-mem-box]') ? [root] : [...root.querySelectorAll('.utb, [data-mem-box]')];
      for (const bar of bars) {
        if (bar._utbObs) continue;
        bar._utbObs = new ResizeObserver(() => utbStatusTips(bar));
        bar._utbObs.observe(bar);
      }
    }
  }
  function kitOn(root = document) {
    choiceLayout(root);
    utbStatusTips(root);
    scrollMount(root, true);
    if (document.fonts && document.fonts.ready) document.fonts.ready.then(() => { choiceLayout(root); utbStatusTips(root); scrollMount(root); });
    if (typeof MutationObserver === 'function' && !root._utbMut) {
      const target = root === document ? document.documentElement : root;
      if (target) {
        root._utbMut = new MutationObserver(recs => {
          const bars = new Set();
          for (const r of recs) {
            const t = r.target && r.target.nodeType === 1 ? r.target : r.target && r.target.parentElement;
            const b0 = t && t.closest && t.closest('.utb');
            if (b0 && (t.closest('.utb-status') || r.type === 'childList')) bars.add(b0);
            for (const n of r.addedNodes || []) {
              if (n.nodeType !== 1) continue;
              if (n.matches && n.matches('.utb')) bars.add(n);
              else if (n.querySelectorAll) for (const b of n.querySelectorAll('.utb')) bars.add(b);
            }
          }
          for (const b of bars) utbStatusTips(b);
        });
        root._utbMut.observe(target, { childList: true, subtree: true, characterData: true });
      }
    }
    // the one lightbox this page opened from a thumbnail; a lightbox a page drew itself is left alone
    let last = null, mine = null;
    const close = () => { const lb = mine; if (!lb || !lb.isConnected) { mine = null; return false; } lb.remove(); mine = null; if (last) { last.setAttribute('aria-expanded', 'false'); last.focus({ preventScroll: true }); } last = null; return true; };
    root.addEventListener('input', e => {
      const r = e.target.closest && e.target.closest('[data-rng2]'); if (r && e.target.matches('input[type="range"]')) range2Sync(r, e.target);
      const d = e.target.closest && e.target.closest('[data-doc-ed]'); if (d && e.target.matches('textarea')) docEdSync(d);
    });
    root.addEventListener('keydown', e => {
      const rng2 = e.target.closest && e.target.closest('[data-rng2]');
      if (rng2 && e.target.matches('input[type="range"]') && !e.target.disabled) {
        const inp = e.target, min = +inp.min, max = +inp.max, step = +inp.step || 1;
        const lo = rng2.querySelector('.rng2-lo'), hi = rng2.querySelector('.rng2-hi');
        const loLim = inp === hi ? +lo.value + step : min, hiLim = inp === lo ? +hi.value - step : max;
        let next = null;
        if (e.key === 'PageUp') next = Math.min(hiLim, +inp.value + 10 * step);
        else if (e.key === 'PageDown') next = Math.max(loLim, +inp.value - 10 * step);
        else if (e.key === 'Home') next = loLim;
        else if (e.key === 'End') next = hiLim;
        if (next !== null) {
          e.preventDefault();
          if (+inp.value !== next) { inp.value = String(next); range2Sync(rng2, inp); inp.dispatchEvent(new Event('input', { bubbles: true })); inp.dispatchEvent(new Event('change', { bubbles: true })); }
          else range2Sync(rng2, inp);
          return;
        }
      }
    });
    root.addEventListener('click', e => {
      const cp = e.target.closest && e.target.closest('[data-copy]'); if (cp && !cp.disabled && cp.getAttribute('aria-disabled') !== 'true') { copyRun(cp); return; }
    });
    // the nearer handle takes the pointer, so two handles that touch can both still be moved
    root.addEventListener('pointerdown', e => { const t = e.target.closest && e.target.closest('.rng2-track'); if (!t) return; const lo = t.querySelector('.rng2-lo'), hi = t.querySelector('.rng2-hi'), b = t.getBoundingClientRect(), tw = parseFloat(getComputedStyle(t).getPropertyValue('--tw')) || 12, x = v => b.left + tw / 2 + (b.width - tw) * (v - lo.min) / (lo.max - lo.min); const nearLo = Math.abs(e.clientX - x(+lo.value)) < Math.abs(e.clientX - x(+hi.value)) || (+lo.value === +hi.value - (+lo.step || 1) && e.clientX < x(+lo.value)); lo.classList.toggle('is-top', nearLo); hi.classList.toggle('is-top', !nearLo); }, true);
    // v3.2.14 (D100 · theme ★33): a press on the bare track (desktop and touch alike) moves the nearer handle there and keeps it on top
    root.addEventListener('pointerdown', e => {
      const t = e.target.closest && e.target.closest('.rng2-track'); if (!t || (e.target !== t && !e.target.classList.contains('rng2-fill')) || e.button > 0) return;
      const lo = t.querySelector('.rng2-lo'), hi = t.querySelector('.rng2-hi'); if (!lo || !hi || lo.disabled) return;
      const r = t.closest('[data-rng2]'), inp = lo.classList.contains('is-top') ? lo : hi, tw = parseFloat(getComputedStyle(t).getPropertyValue('--tw')) || 12, step = +inp.step || 1, min = +inp.min, max = +inp.max;
      const set = x => { const b = t.getBoundingClientRect(), f = Math.min(1, Math.max(0, (x - b.left - tw / 2) / (b.width - tw)));
        let v = Math.round((min + f * (max - min)) / step) * step;
        v = inp === lo ? Math.min(v, +hi.value - step) : Math.max(v, +lo.value + step);
        v = Math.min(max, Math.max(min, v));
        if (+inp.value !== v) { inp.value = v; if (r) range2Sync(r, inp); inp.dispatchEvent(new Event('input', { bubbles: true })); }
        else if (r) range2Sync(r, inp); };
      e.preventDefault(); inp.focus({ preventScroll: true }); t.setPointerCapture?.(e.pointerId); set(e.clientX);
      const move = ev => set(ev.clientX), up = () => { t.removeEventListener('pointermove', move); t.removeEventListener('pointerup', up); t.removeEventListener('pointercancel', up); inp.dispatchEvent(new Event('change', { bubbles: true })); };
      t.addEventListener('pointermove', move); t.addEventListener('pointerup', up); t.addEventListener('pointercancel', up);
    });
    root.addEventListener('click', e => {
      const x = e.target.closest('[data-lightbox-close]'); if (x) { if (x.closest('[data-lightbox]') === mine) close(); return; }
      const t = e.target.closest('[data-thumb]'); if (!t) return;
      close(); last = t; t.setAttribute('aria-expanded', 'true');
      const host = t.closest('[data-lightbox-host]') || document.body, img = t.querySelector('img');
      host.append(toNodes(host, lightbox({ src: t.dataset.full || img.getAttribute('src'), alt: t.dataset.alt || '', meta: t.dataset.meta || '' })));
      mine = host.lastElementChild; mine.querySelector('[data-lightbox-close].btn').focus({ preventScroll: true });
    });
    root.addEventListener('keydown', e => { if (e.key === 'Escape' && close()) e.stopPropagation(); });
    // I5 (touch): an icon-only control has no visible word, and touch has no hover. A press held for 500 ms shows the name
    // (the same tooltip a mouse gets) and the release that follows does not fire the action. The name goes 1.5 s after release,
    // or at the next touch. The page's tooltip shows it: this sends "tip-hold" with the control, and "tip-release" after.
    // v3.2.6.1 (item 7, D92): a .to-ic button has no tooltip (its word is its label); while its word is hidden (under 600 px) it is
    // icon-only, and the held press shows its name: the page's tooltip shows its aria-label.
    const holdable = t => { const b = t.closest && t.closest('[data-tip], .to-ic'); if (!b || b.hasAttribute('data-tip')) return b; const l = b.querySelector('.lbl'); return l && !l.getClientRects().length ? b : null; };
    let hold = null, held = null;
    root.addEventListener('pointerdown', e => { if (e.pointerType !== 'touch' && e.pointerType !== 'pen') return; const b = holdable(e.target); clearTimeout(hold); held = null; if (!b || !b.matches('button, a, [role="button"]')) return;
      hold = setTimeout(() => { held = b; b.dispatchEvent(new CustomEvent('tip-hold', { bubbles: true })); }, 500); });
    for (const ev of ['pointerup', 'pointercancel', 'pointermove']) root.addEventListener(ev, e => { if (ev === 'pointermove' && Math.abs(e.movementX) + Math.abs(e.movementY) < 8) return; clearTimeout(hold); if (held && ev !== 'pointermove') held.dispatchEvent(new CustomEvent('tip-release', { bubbles: true })); });
    root.addEventListener('click', e => { if (held && e.target.closest && e.target.closest('[data-tip], .to-ic') === held) { e.preventDefault(); e.stopImmediatePropagation(); } held = null; }, true);
    root.addEventListener('contextmenu', e => { if (held) e.preventDefault(); });
    // I1: a click chooses; the arrow keys move to the next option that is not disabled, wrap round, and choose it (a radio group)
    root.addEventListener('click', e => { const b = e.target.closest && e.target.closest('[data-choice] [role="radio"]'); if (b) choicePick(b.closest('[data-choice]'), b); });
    root.addEventListener('keydown', e => { const b = e.target.closest && e.target.closest('[data-choice] [role="radio"]'); if (!b) return; const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[e.key], g = b.closest('[data-choice]'), all = [...g.querySelectorAll('[role="radio"]:not([disabled])')];
      const to = e.key === 'Home' ? all[0] : e.key === 'End' ? all[all.length - 1] : step ? all[(all.indexOf(b) + step + all.length) % all.length] : null; if (!to) return; e.preventDefault(); choicePick(g, to); to.focus({ preventScroll: true }); });
  }

  // D41 chosen version trigger = Idea B: trailing ▾ inside the edge chip, opens a popover with the rest
  function versionRow(popOpen = false) {
    const rest = `<span class="ver-chip"><i>Pod</i><b>2.4.1</b></span><span class="ver-chip"><i>Orca</i><b>1.10.2</b></span><span class="ver-chip info"><i>sleeping</i><b>12 worktrees</b></span><span class="ver-chip"><i>digest</i><b>09:00 · next 21:00</b></span>`;
    return `<div class="ver-row" aria-label="Versions">
      <span class="ver-chip ok"><i>dev</i><b>5.0.145</b>${sg('ok')}</span>
      <span class="ver-chip warn"><i>edge</i><b>5.0.143</b><span class="vs">${sg('warn')}2 behind</span><span class="ver-anchor" data-pop-anchor><button type="button" class="ver-chip-btn" data-ver-toggle aria-expanded="${popOpen ? 'true' : 'false'}" aria-haspopup="dialog" aria-label="Show 4 more versions">${ic('down', 'ic-xs')}</button><div class="ver-pop" data-ver-pop data-pop role="dialog" aria-label="4 more versions"${popOpen ? '' : ' hidden'}>${rest}</div></span></span>
      <span class="ver-more">${rest}</span>
    </div>`;
  }

  /* ==========================================================================
     CHARTS (D30 · D31 · D35 · D36) · the data table sits under the plot on the
     same column grid, so every bar stands on its own numbers.
     ========================================================================== */
  function barChart(o) {
    const { id, cols, series, rows, ticks, gut = 56, gutN = gut, grouped = false, unit = '', colHead = '', extraRows = [], withTable = true, busy = '', stack = null } = o;
    const N = cols.length, max = ticks[ticks.length - 1];
    const pct = v => +(v / max * 100).toFixed(2), sCls = c => c ? esc(c) : '';
    const colHtml = cols.map((c, i) => {
      const vals = series.map((s, k) => rows[k][i]);
      const tip = `${c.full || c.label}: ${series.map((s, k) => `${s.name} ${vals[k]}${unit}`).join(' · ')}`;
      if (grouped) {
        return `<div class="fbar-col${c.today ? ' is-today' : ''}" data-tip="${esc(tip)}"><div class="fbar-group">${series.map((s, k) =>
          `<div class="fbar-one"><span class="fbar-val">${esc(vals[k])}</span><div class="fbar-seg${s.cls ? ' ' + sCls(s.cls) : ''}"${s.identity ? ` data-identity="${esc(s.identity)}"` : ''} style="height:${pct(vals[k])}%"></div></div>`).join('')}</div></div>`;
      }
      const tot = vals.reduce((a, b) => a + b, 0);
      return `<div class="fbar-col${c.today ? ' is-today' : ''}" data-tip="${esc(tip)}"><div class="fbar-stack"><span class="fbar-val">${Number.isInteger(tot) ? tot : esc(Number(tot).toFixed(1))}</span>${(stack ? [...stack].reverse() : [...series.keys()].reverse()).map(k =>
        vals[k] > 0 ? `<div class="fbar-seg ${sCls(series[k].cls)}" style="height:${pct(vals[k])}%"></div>` : '').join('')}</div></div>`;
    }).join('');
    const legend = series.length > 1 || o.legend ? `<div class="fchart-legend">${series.map(s => `<span class="fchart-leg-i"${s.identity ? ` data-identity="${esc(s.identity)}"` : ''}>${s.identity ? provIc(s.identity) : `<i class="ch-sw ${sCls(s.cls)}"></i>`}<span>${esc(s.name)}</span></span>`).join('')}${esc(o.legend || '')}</div>` : '';
    const rowHead = s => s.identity ? `<span class="rh" data-identity="${esc(s.identity)}">${provIc(s.identity)}<span class="rh-n">${esc(s.name)}</span></span>` : `<span class="rh"><i class="ch-sw ${sCls(s.cls)}"></i><span class="rh-n">${esc(s.short || s.name)}</span></span>`;
    const table = withTable ? `<table class="chart-tbl aligned"><caption class="vh">${esc(o.caption || id)}</caption><colgroup><col class="c-g">${cols.map(() => '<col>').join('')}</colgroup>
      <thead><tr><th scope="col" class="c-h">${esc(colHead)}</th>${cols.map(c => `<th scope="col"${c.today ? ' class="is-today"' : ''}>${esc(c.label)}</th>`).join('')}</tr></thead>
      <tbody>${series.map((s, k) => `<tr><th scope="row">${rowHead(s)}</th>${rows[k].map((v, i) => `<td${cols[i].today ? ' class="is-today"' : ''}>${esc(v)}</td>`).join('')}</tr>`).join('')}${extraRows.map(([name, vals]) => `<tr class="is-sum"><th scope="row"><span class="rh"><span class="rh-n">${esc(name)}</span></span></th>${vals.map((v, i) => `<td${cols[i].today ? ' class="is-today"' : ''}>${esc(v)}</td>`).join('')}</tr>`).join('')}</tbody></table>` : '';
    return `<div class="fchart" data-fluid-chart="${esc(id)}" style="--gut:${+gut}px;--gut-n:${+gutN}px"${busy ? ' aria-busy="true"' : ''}>
      ${busy ? `<div class="chart-busy-bar"><span>${sg('working')} ${esc(busy)}</span><span>old data stays visible</span></div>` : ''}${legend}
      <div class="fchart-plot" role="img" aria-label="${esc(o.caption || id)}" style="grid-template-columns:var(--g) repeat(${N},minmax(0,1fr))">
        <div class="fy" aria-hidden="true">${ticks.map(t => `<span style="bottom:${pct(t)}%">${esc(t)}</span>`).join('')}</div>
        <div class="fgrid" aria-hidden="true">${ticks.slice(1).map(t => `<i style="bottom:${pct(t)}%"></i>`).join('')}</div>
        ${colHtml}
      </div>${table}
    </div>`;
  }

  /* ==========================================================================
     LATENCY METER (C17 · C18 · D61–D63) · round trip to dev, live
     One sample every 2 s per link, the last 5 minutes (150 samples), null = a lost reply.
     Cost rules (D63): one path per graph, redrawn once per sample; the movement is one
     compositor animation of the graph's own box per sample (transform only, no script
     per frame); nothing is drawn while the graph is off screen or the tab is hidden;
     no layout is read while it runs. Reduced motion: values update, nothing slides.
     ========================================================================== */
  const LAT = { WIN: 150, MINI: 150, STEP: 2000, WARN: 150, STALE: 15000, OFFLINE: 5, YMIN: 250 };
  const LAT_LINKS = {
    fold: { name: 'phone ↔ dev', base: 9, seed: 11 },
    ...Object.fromEntries(deployment.workstations.map((name, i) =>
      [name, { name: name + ' ↔ dev', base: i ? 22 : 18, seed: i ? 9 : 5 }])),
    edge: { name: 'dev ↔ ' + deployment.edge, base: 4, seed: 3 },
  };
  const latLink = link => Object.hasOwn(LAT_LINKS, link)
    ? LAT_LINKS[link]
    : { name: link + ' ↔ dev', base: 18, seed: 5 };
  const latRand = seed => () => (seed = (seed * 1103515245 + 12345) % 2147483648) / 2147483648;
  // the sample stream the deck plays for the phone: a calm minute, a spike over 150 ms, one lost reply
  const LAT_STREAM = (() => { const r = latRand(7), a = []; for (let i = 0; i < 60; i++) a.push(8 + Math.round(r() * 5)); a.splice(34, 4, 168, 214, 190, 156); a[50] = null; return a; })();
  const latNext = (link, i) => link === 'fold' ? LAT_STREAM[i % LAT_STREAM.length] : latLink(link).base - 1 + (i * 7 + latLink(link).seed * 3) % 5;
  // WIN + 1 samples: the oldest one sits just off the left edge, so the line reaches the edge while it slides
  const latSample = (state = 'live', link = 'fold') => {
    const L = latLink(link), r = latRand(L.seed), n = LAT.WIN + 1, a = []; for (let i = 0; i < n; i++) a.push(L.base - 1 + Math.round(r() * 5));
    if (link !== 'fold') { if (state === 'offline') a.fill(null); return a; }
    if (state === 'live' || state === 'stale') { a.splice(97, 4, 168, 214, 190, 156); a[122] = null; a[150] = 9; }
    if (state === 'warning') { a[61] = null; a.splice(143, 8, 96, 148, 171, 188, 203, 196, 208, 212); }
    if (state === 'offline') { a.splice(97, 2, 162, 181); for (let i = 139; i < n; i++) a[i] = null; }
    return a;
  };
  const latStats = all => { const a = all.slice(-LAT.WIN), v = a.filter(x => x != null).sort((x, y) => x - y), q = p => v.length ? v[Math.min(v.length - 1, Math.ceil(p * v.length) - 1)] : null; return { median: q(0.5), p95: q(0.95), worst: v.length ? v[v.length - 1] : null, lost: a.length - v.length, n: a.length }; };
  const latMax = a => Math.max(LAT.YMIN, Math.ceil(Math.max(0, ...a.filter(x => x != null)) / 50) * 50);
  // a mini graph has no axis, so it scales to its own window: at least 40 ms, a quarter above the worst value
  const latMiniMax = a => Math.max(40, Math.ceil(Math.max(0, ...latView(a, LAT.MINI).filter(x => x != null)) * 1.25 / 10) * 10);
  // n samples across a viewBox of n × 2 units (x) by 100 (y, 0 = the scale maximum); a lost reply breaks the line and gets a tick on the axis
  const latView = (a, n) => a.slice(-(n + 1));
  const latPath = (a, max, n) => { const v = latView(a, n); let d = '', pen = false; v.forEach((y0, i) => { if (y0 == null) { pen = false; return; } const x = (i - 1) * 2, y = +(100 - Math.min(y0, max) / max * 100).toFixed(1); d += pen ? `L${x} ${y}` : (v[i + 1] == null ? `M${x - 0.6} ${y}H${x + 0.6}` : `M${x} ${y}`); pen = true; }); return d; };
  const latLost = (a, n) => latView(a, n).map((v, i) => v == null ? `M${(i - 1) * 2} 100V86` : '').join('');
  const latNow = (a, state) => {
    const last = a[a.length - 1], tail = a.slice(-LAT.OFFLINE), prev = [...a].reverse().find(x => x != null);
    if (state === 'stale') return { tone: 'stale', g: 'neutral', text: `last ${prev} ms · 16:18`, big: prev, unit: 'ms', note: 'no new value for 15 s' };
    if (tail.every(x => x == null)) return { tone: 'danger', g: 'danger', text: 'offline', big: 'offline', unit: '', note: prev == null ? 'no answer in the last 5 minutes' : 'no answer since 16:18' };
    if (last == null) return { tone: 'danger', g: 'danger', text: 'no reply', big: prev, unit: 'ms', note: 'one reply lost' };
    return last > LAT.WARN ? { tone: 'warn', g: 'warn', text: `${last} ms`, big: last, unit: 'ms', note: `above ${LAT.WARN} ms` } : { tone: 'ok', g: 'ok', text: `${last} ms`, big: last, unit: 'ms', note: 'round trip, every 2 s' };
  };
  const latNowHtml = (now, stale) => `<span class="lat-now t-${esc(now.tone)}" data-lat-now>${sgPlain(now.g)}<b>${esc(stale ? 'last ' + now.big : now.big)}</b>${now.unit ? `<small>${esc(now.unit)}</small>` : ''}</span>`;
  const latLabel = (name, s, now) => `${name} ${now.text}. Last 5 minutes: ${s.median == null ? 'no answers' : `median ${s.median} ms, 95th percentile ${s.p95} ms, worst ${s.worst} ms`}, ${s.lost} of ${s.n} replies lost.`;
  const latSvg = (a, max, n) => `<svg viewBox="0 0 ${n * 2} 100" preserveAspectRatio="none" aria-hidden="true" focusable="false" data-lat-svg><path class="lat-line" data-lat-line d="${latPath(a, max, n)}"/><path class="lat-lost" data-lat-lost d="${latLost(a, n)}"/></svg>`;
  const LAT_SCREEN = { live: ['ok', '84 ms'], stale: ['stale', 'last 84 ms · 16:18'], warning: ['warn', '340 ms'], offline: ['danger', 'no picture'] };
  const latTone = (t, text) => t === 'stale' ? `<span class="st lat-stale">${sgPlain('neutral')}<span>${esc(text)}</span></span>` : st(t, text);
  const latAttrs = (link, state, max, live) => `data-lat data-lat-link="${esc(link)}" data-state="${esc(state)}" data-max="${+max}"${live && state === 'live' ? ' data-lat-live' : ''}`;
  // the full meter: the Phone side panel, the System node drawer, and the sheet on the Fold cover
  const latMeter = ({ state = 'live', live = false, link = 'fold', screen = link === 'fold' } = {}) => {
    const a = latSample(state, link), s = latStats(a), max = latMax(a), now = latNow(a, state), wy = (LAT.WARN / max * 100).toFixed(2), name = latLink(link).name;
    const stat = (k, v) => `<div><dt>${k}</dt><dd data-lat-${k}>${v == null ? 'none' : v + ' ms'}</dd></div>`;
    return `<section class="lat" ${latAttrs(link, state, max, live)} aria-label="Latency, ${esc(name)}">
      <div class="lat-head"><span class="lat-name">${esc(name)}</span>${latNowHtml(now)}<span class="lat-note" data-lat-note>${state === 'stale' ? now.text : now.note}</span></div>
      <div class="lat-plot" role="img" aria-label="${esc(latLabel(name, s, now))}" data-lat-plot>
        <div class="lat-y" aria-hidden="true"><span style="bottom:100%" data-lat-ymax>${max}</span><span style="bottom:${wy}%" data-lat-ywarn>${LAT.WARN}</span><span style="bottom:0">0</span></div>
        <div class="lat-area"><i class="lat-grid" style="bottom:100%"></i><i class="lat-grid" style="bottom:50%"></i>${latSvg(a, max, LAT.WIN)}<i class="lat-warn" data-lat-warn style="bottom:${wy}%"><span>! ${LAT.WARN} ms</span></i></div>
        <div class="lat-x" aria-hidden="true"><span>5 min ago</span><span>one sample every 2 s</span><span>now</span></div>
      </div>
      <dl class="lat-stats">${stat('median', s.median)}${stat('p95', s.p95)}${stat('worst', s.worst)}<div><dt>lost</dt><dd data-lat-lostn>${s.lost} of ${s.n}</dd></div></dl>
      ${screen ? `<div class="lat-screen"><span>your screen</span>${latTone(...LAT_SCREEN[state])}<small>tap to picture, median of the last 10</small></div>` : ''}
    </section>`;
  };
  // Fold cover: one 44 px row under the phone keys; it opens the full meter as a sheet
  const latStrip = ({ state = 'live', live = false, open = false, id = 'lat-sheet', link = 'fold' } = {}) => {
    const a = latSample(state, link), max = latMiniMax(a), now = latNow(a, state), name = latLink(link).name;
    return `<button type="button" class="lat-strip" ${latAttrs(link, state, max, live)} data-lat-mini data-lat-open="${esc(id)}" aria-expanded="${open ? 'true' : 'false'}" aria-controls="${esc(id)}" aria-label="${esc(name)} ${now.text}. ${open ? 'Close' : 'Open'} the latency meter"><span class="lat-name">${esc(name)}</span>${latNowHtml(now, state === 'stale')}<span class="lat-mini">${latSvg(a, max, LAT.MINI)}</span>${ic(open ? 'down' : 'up', 'ic-xs')}</button>`;
  };
  // a link label on the System map: the number, and from tablet width the mini graph
  const latChip = ({ link, state = 'live', live = true, num = false, cls = '', style = '' }) => {
    const a = latSample(state, link), max = latMiniMax(a), now = latNow(a, state), name = latLink(link).name;
    return `<span class="lat-chip${num ? ' num' : ''}${cls ? ' ' + esc(cls) : ''}" ${latAttrs(link, state, max, live)} data-lat-mini${style ? ` style="${esc(style)}"` : ''} role="img" aria-label="${esc(name)} ${now.text}">${latNowHtml(now)}${num ? '' : `<span class="lat-mini">${latSvg(a, max, LAT.MINI)}</span>`}</span>`;
  };
  // the live stream: one 2 s tick for every live meter on the page
  const LAT_RUN = { set: new Set(), timer: 0, i: 0, draws: 0 };
  const latReduced = () => matchMedia('(prefers-reduced-motion: reduce)').matches;
  const latOn = () => document.documentElement.dataset.amPlay !== 'off' && !document.hidden;
  function latDraw(el) {
    const m = el._lat, mini = el.hasAttribute('data-lat-mini'), n = mini ? LAT.MINI : LAT.WIN, max = mini ? latMiniMax(m.a) : latMax(m.a), now = latNow(m.a, 'live');
    m.dirty = false; LAT_RUN.draws++;
    if (m.line) { m.line.setAttribute('d', latPath(m.a, max, n)); m.lost.setAttribute('d', latLost(m.a, n)); }
    const nowEl = el.querySelector('[data-lat-now]'), cls = `lat-now t-${now.tone}`;
    if (nowEl.className !== cls) nowEl.className = cls;
    nowEl.querySelector('.sg').className = 'sg g-' + now.g; nowEl.querySelector('b').textContent = now.big;
    if (mini) { if (el.hasAttribute('data-lat-open')) el.setAttribute('aria-label', `${m.name} ${now.text}. ${el.getAttribute('aria-expanded') === 'true' ? 'Close' : 'Open'} the latency meter`); else el.setAttribute('aria-label', `${m.name} ${now.text}`); }
    else {
      const s = latStats(m.a), set = (k, t) => { const e = el.querySelector(`[data-lat-${k}]`); if (e.textContent !== t) e.textContent = t; };
      set('median', s.median + ' ms'); set('p95', s.p95 + ' ms'); set('worst', s.worst + ' ms'); set('lostn', `${s.lost} of ${s.n}`); set('note', now.note);
      if (+el.dataset.max !== max) { el.dataset.max = max; const wy = (LAT.WARN / max * 100).toFixed(2) + '%'; set('ymax', String(max)); el.querySelector('[data-lat-ywarn]').style.bottom = wy; el.querySelector('[data-lat-warn]').style.bottom = wy; }
      el.querySelector('[data-lat-plot]').setAttribute('aria-label', latLabel(m.name, s, now));
    }
    // the newest sample enters from the right: the graph's box slides one sample to the left over the 2 s, on the compositor
    if (m.svg && !latReduced() && m.svg.animate) { m.anim?.cancel(); m.anim = m.svg.animate([{ transform: `translateX(${(100 / n).toFixed(4)}%)` }, { transform: 'translateX(0)' }], { duration: LAT.STEP, easing: 'linear' }); }
  }
  function latTick() {
    if (!latOn()) return;
    const i = LAT_RUN.i++;
    for (const el of LAT_RUN.set) { const m = el._lat; m.a.push(latNext(m.link, i)); if (m.a.length > LAT.WIN + 1) m.a.shift(); if (m.vis) latDraw(el); else m.dirty = true; }
  }
  const LAT_IO = typeof IntersectionObserver === 'function' ? new IntersectionObserver(es => { for (const e of es) { const m = e.target._lat; if (!m) continue; m.vis = e.isIntersecting; if (!m.vis) { m.anim?.cancel(); m.anim = null; } } }) : null;
  function latMount(scope = document) {
    if (/[?&]still\b/.test(location.search)) return;
    for (const el of scope.querySelectorAll('[data-lat-live]')) {
      if (el._lat) continue;
      const link = el.dataset.latLink;
      el._lat = { link, name: latLink(link).name, a: latSample('live', link), svg: el.querySelector('[data-lat-svg]'), line: el.querySelector('[data-lat-line]'), lost: el.querySelector('[data-lat-lost]'), vis: !LAT_IO, dirty: false, anim: null };
      LAT_RUN.set.add(el); if (LAT_IO) LAT_IO.observe(el);
    }
    for (const el of [...LAT_RUN.set]) if (!el.isConnected) { LAT_RUN.set.delete(el); LAT_IO?.unobserve(el); }
    if (LAT_RUN.set.size && !LAT_RUN.timer) LAT_RUN.timer = setInterval(latTick, LAT.STEP);
    if (!LAT_RUN.set.size && LAT_RUN.timer) { clearInterval(LAT_RUN.timer); LAT_RUN.timer = 0; }
  }

  // shared exports (D51 contract); the deck sample data after this point is not part of the contract
  window.CEUI = { deployment, PROV_PATH, provIc, ic, GLYPH, toneCls, sgName, sg, sgPlain, RM, RM_RE, rm, rmR, st, badge, kindInline, gitSym, diff, esc, raw, url, useSink, setMarkup, LANES, laneOf, repo, iss, DEFAULTS, tierOf, isTouch, PLACES, INBOX_KIND_WORD, inboxKindWord, inboxCount, inboxName, inboxList, topBar, utbStatusTips, tabStrip, wbTabs, pwTabs, filesTabs, tSelect, MON, DOW, dShort, dateCal, datePicker, listRow, listRows, timeline, stackBar, toolbar, btnIc, KEEP_WORD, SEND_WORD, SEND_QUIET, copyBtn, copyFeedback, copyRun, scrollArea, scrollMount, money, moneyFmt, moneyBars, choice, choicePick, choiceLayout, thumb, lightbox, range2, range2Text, range2Sync, docEditor, docCount, docEdSync, WAIT_CAP_MIN, waitCap, HIT_PX, hitLayout, hitCells, kitOn, versionRow, barChart, LAT, LAT_LINKS, LAT_STREAM, LAT_RUN, latSample, latNext, latStats, latMax, latMiniMax, latPath, latNow, latMeter, latStrip, latChip, latDraw, latTick, latMount };
})();
