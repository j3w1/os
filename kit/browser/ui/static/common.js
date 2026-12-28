// Shared by the OM Browser pages. Everything is built with DOM calls and textContent: data from the
// controller never becomes markup. No token is ever put in a URL: the CSRF token travels in a header.
// The markup uses the generated theme's classes (theme.css, j3w1/theme): a tone is always named on a badge or an
// alert, a state is an ARIA attribute, and the text always says what a colour shows.

// Read once from the page; a module loaded with no page (a node driver of the Workboard) has none.
const csrfMeta = globalThis.document ? document.querySelector('meta[name="om-csrf"]') : null;
export const csrf = csrfMeta ? csrfMeta.content : '';

export class ApiError extends Error {
    constructor(code, status) {
        super(code);
        this.code = code;
        this.status = status;
    }
}

function feedbackNode(root) {
    return root?.getElementById ? root.getElementById('banner') : root?.querySelector?.('#banner');
}

function paintFeedback(node, text) {
    if (!node) return;
    node.textContent = text || '';
    node.hidden = !text;
}

export function banner(text, scope = globalThis.document) {
    paintFeedback(feedbackNode(scope), text);
}

function apiRequestInit(method) {
    return {
        method,
        credentials: 'same-origin',
        cache: 'no-store',
        redirect: 'error',
        headers: { 'X-OM-CSRF': csrf },
    };
}

async function sendApiRequest(path, init) {
    return fetch(path, init);
}

// The compact Workboard starts its authenticated read before its renderer loads.
export function startApiRead(path) {
    return sendApiRequest(path, apiRequestInit('GET'));
}

// A 403 means the session ended (a controller restart) or the request was not allowed.
export async function readApiResponse(request, scope = globalThis.document) {
    const feedback = feedbackNode(scope);
    let response;
    try {
        response = await request;
    } catch (e) {
        throw new ApiError('unreachable', 0);
    }
    if (response.status === 403) {
        // A page that marks its banner data-owned shows its own words for a refused session (the Workboard).
        if (!feedback?.hasAttribute('data-owned')) {
            paintFeedback(feedback, 'This page is no longer allowed to act (the session ended or the controller restarted). Reload the page.');
        }
        throw new ApiError('forbidden', 403);
    }
    let doc = null;
    try {
        doc = await response.json();
    } catch (e) {
        throw new ApiError('bad_answer', response.status);
    }
    if (!doc.ok) {
        const error = new ApiError(doc.code || 'failed', response.status);
        if ((response.status === 400 || response.status === 409) && typeof doc.message === 'string') {
            error.refusalMessage = doc.message.slice(0, 200);
        }
        throw error;
    }
    return doc;
}

export async function api(method, path, body, signal, scope = globalThis.document, priority) {
    const init = apiRequestInit(method);
    if (body !== undefined) {
        init.headers['Content-Type'] = 'application/json';
        init.body = JSON.stringify(body);
    }
    if (signal) { init.signal = signal; }
    if (priority) { init.priority = priority; }
    return readApiResponse(sendApiRequest(path, init), scope);
}

export function el(tag, attrs, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs || {})) {
        if (value === undefined || value === null || value === false) { continue; }
        if (key === 'class') { node.className = value; }
        else if (key === 'text') { node.textContent = value; }
        else if (key.startsWith('on')) { node.addEventListener(key.slice(2), value); }
        else { node.setAttribute(key, value === true ? '' : String(value)); }
    }
    for (const child of children.flat()) {
        if (child === undefined || child === null || child === false) { continue; }
        node.append(child instanceof Node ? child : document.createTextNode(String(child)));
    }
    return node;
}

export function clear(node) {
    while (node.firstChild) { node.removeChild(node.firstChild); }
    return node;
}

export function bytes(n) {
    if (typeof n !== 'number' || !isFinite(n)) { return '—'; }
    const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
    let i = 0;
    while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
    return (i === 0 ? String(n) : n.toFixed(n < 10 ? 1 : 0)) + ' ' + units[i];
}

// All page clocks use the deployment zone, including when the device is elsewhere.
function pageZone() {
    try {
        const meta = globalThis.document?.querySelector('meta[name="om-deployment"]');
        const zone = JSON.parse(meta?.content || '{}').timeZone;
        if (typeof zone !== 'string' || !/^[A-Za-z]/.test(zone)) throw new RangeError();
        new Intl.DateTimeFormat('en', { timeZone: zone });
        return zone;
    } catch {
        const message = 'The deployment time zone is missing or invalid. Check time_zone in Settings.';
        if (globalThis.document?.body) document.body.textContent = message;
        throw new Error(message);
    }
}
const zone = pageZone();
const format = (locale, options) => new Intl.DateTimeFormat(locale, { ...options, timeZone: zone });
export const zoneLabel = format('en-US', { timeZoneName: 'longGeneric' }).formatToParts()
    .find(part => part.type === 'timeZoneName').value.replace(/ (?:Standard )?Time$/, '');
const clock = { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' };
const seconds = format('en-GB', { ...clock, second: '2-digit' });
export const fmtClock = format('en-GB', clock);
export const fmtDay = format('en-CA', { year: 'numeric', month: '2-digit', day: '2-digit' });
export const fmtWeekday = format('en-US', { weekday: 'short' });
export const fmtShortDate = format('en-US', { month: 'short', day: 'numeric' });
export const fmtMonth = format('en-US', { month: 'short' });
export const fmtDayNum = format('en-US', { day: 'numeric' });
export const fmtDayMonth = format('en-GB', { day: 'numeric', month: 'short' });
export const fmtYear = format('en-US', { year: 'numeric' });
export const DAY_MS = 86400000;
export const inRange = ms => Number.isFinite(ms) && Math.abs(ms) <= 8.64e15 ? ms : NaN;
export const chinaDay = ms => Number.isFinite(inRange(ms)) ? fmtDay.format(ms) : '';
export const chinaClock = ms => Number.isFinite(inRange(ms)) ? fmtClock.format(ms) : '';
export const chinaDate = ms => Number.isFinite(inRange(ms)) ? fmtShortDate.format(ms) : '';
export const chinaWeekday = ms => Number.isFinite(inRange(ms)) ? fmtWeekday.format(ms) : '';

// UTC here numbers calendar labels, so consecutive dates always differ by one.
export const dayDelta = (a, b) => (Date.parse(chinaDay(a)) - Date.parse(chinaDay(b))) / DAY_MS;
const wallTime = ms => Date.parse(chinaDay(ms) + 'T' + seconds.format(ms) + 'Z') + new Date(ms).getUTCMilliseconds();
export const wallDelta = (a, b) => wallTime(a) - wallTime(b);

export function calendarTime(date, hour = 12, shift = 0) {
    const target = Date.parse(date) + shift * DAY_MS + hour * 3600000;
    if (!Number.isFinite(target)) return NaN;
    // Start with the preceding offset (first occurrence in a fold), then correct at
    // the requested hour. In a gap, keep the forward adjustment to the first valid time.
    const offset = ms => wallTime(ms) - ms;
    const first = target - offset(target - DAY_MS);
    const corrected = target - offset(first);
    return corrected < first && wallTime(corrected) < target ? first : corrected;
}
export const dayStart = (ms, shift = 0) => calendarTime(chinaDay(ms), 0, shift);
export function dayElapsed(ms) {
    const start = dayStart(ms);
    return (ms - start) / (dayStart(ms, 1) - start);
}

// Files and Passwords count six previous dates. Work and Previews use a rolling six-day window.
export function chinaWhen(ms, now = Date.now(), { year = false, rolling = false, future = false } = {}) {
    if (!Number.isFinite(inRange(ms))) return '';
    const days = dayDelta(now, ms);
    if (days === 0) return chinaClock(ms);
    if ((days > 0 || future) && (rolling ? Math.abs(wallDelta(now, ms)) < 6 * DAY_MS : days < 7)) {
        return chinaWeekday(ms) + ' ' + chinaClock(ms);
    }
    return chinaDate(ms) + (year && fmtYear.format(ms) !== fmtYear.format(now) ? ', ' + fmtYear.format(ms) : '');
}

export function when(value, options = { year: true }) {
    if (value === undefined || value === null || value === '') { return '—'; }
    const d = typeof value === 'number' ? new Date(value > 1e12 ? value : value * 1000) : new Date(value);
    return isNaN(d.getTime()) ? String(value) : chinaWhen(d.getTime(), Date.now(), options);
}

// The first defined value among dotted paths of an object.
export function pick(obj, ...paths) {
    for (const path of paths) {
        let v = obj;
        for (const part of path.split('.')) {
            v = (v !== null && typeof v === 'object') ? v[part] : undefined;
        }
        if (v !== undefined && v !== null && v !== '') { return v; }
    }
    return undefined;
}

export function show(value) {
    if (value === undefined || value === null || value === '') { return '—'; }
    if (typeof value === 'boolean') { return value ? 'yes' : 'no'; }
    if (typeof value === 'object') {
        if (Array.isArray(value)) { return value.length ? value.map(show).join(', ') : 'none'; }
        const name = pick(value, 'state', 'status', 'label', 'name');
        return name !== undefined ? String(name) : JSON.stringify(value);
    }
    return String(value);
}

// The status events WebSocket, reconnected with a growing pause. onMessage gets each parsed message; onState(open,
// opened) gets each change, and on a close whether that socket had ever opened (one that never did may have met a 403,
// which a browser does not show the page). options.stopped() true ends the reconnecting (#334).
export function events(onMessage, onState, options = {}) {
    let delay = 1000;
    let socket = null;
    function open() {
        if (options.stopped && options.stopped()) { return; }
        let opened = false;
        socket = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/ws/events');
        socket.addEventListener('open', () => { opened = true; delay = 1000; if (onState) { onState(true, true); } });
        socket.addEventListener('message', (e) => {
            try { onMessage(JSON.parse(e.data)); } catch (err) { /* a malformed message is ignored */ }
        });
        socket.addEventListener('close', () => {
            if (onState) { onState(false, opened); }
            setTimeout(open, delay);
            delay = Math.min(delay * 2, 15000);
        });
    }
    open();
    return () => socket;
}

// ---------- the theme's components (theme.css) ----------

// An alert: tone danger, warning, success, info or neutral (always named); role alert for danger, status otherwise.
export function alert(tone, text, title) {
    return el('div', { class: 'alert ' + tone, role: tone === 'danger' ? 'alert' : 'status' },
        el('div', { class: 'alert-content' },
            title ? el('p', { class: 'alert-title', text: title }) : null,
            el('p', { class: 'alert-text', text })));
}

// A badge: tone danger, warning, success, info or neutral (always named); its text says the state.
export function badge(tone, text) {
    return el('span', { class: 'badge ' + tone, text });
}

export function emptyState(heading, text, ...actions) {
    return el('div', { class: 'empty-state' },
        el('span', { class: 'empty-state-glyph', 'aria-hidden': 'true', text: '∅' }),
        el('p', { class: 'empty-state-heading', text: heading }),
        text ? el('p', { class: 'empty-state-text', text }) : null, ...actions);
}

export function loading(label, block) {
    return el(block ? 'div' : 'span', { class: 'loading-indicator' + (block ? ' block' : ''), role: 'status',
        'aria-busy': 'true', text: label || 'Loading…' });
}

// A button of the theme: kind '' (primary), secondary, tertiary, destructive or destructive-filled.
export function button(text, onclick, kind, attrs) {
    return el('button', Object.assign({ type: 'button', class: 'button' + (kind ? ' ' + kind : ''), text, onclick },
        attrs || {}));
}

// Runs `work` with the button busy (aria-busy and disabled), whatever it ends with.
export async function busy(node, work) {
    node.setAttribute('aria-busy', 'true');
    node.disabled = true;
    try {
        return await work();
    } finally {
        node.removeAttribute('aria-busy');
        node.disabled = false;
    }
}

let fieldCount = 0;

// A labelled text field: the theme's box holding the input; returns {box, input}.
export function textField(label, attrs, help) {
    const id = 'f' + (++fieldCount);
    const input = el('input', Object.assign({ id, class: 'text-field-input', autocomplete: 'off', spellcheck: 'false',
        autocapitalize: 'off' }, attrs || {}));
    const box = el('div', { class: 'field' }, el('label', { class: 'field-label', for: id, text: label }),
        el('div', { class: 'text-field' }, input), help ? el('p', { class: 'field-help', text: help }) : null);
    return { box, input };
}

export function textArea(label, attrs, help) {
    const id = 'f' + (++fieldCount);
    const input = el('textarea', Object.assign({ id, class: 'textarea', spellcheck: 'false' }, attrs || {}));
    const box = el('div', { class: 'field' }, el('label', { class: 'field-label', for: id, text: label }), input,
        help ? el('p', { class: 'field-help', text: help }) : null);
    return { box, input };
}

export function selectField(label, options, value, { fieldClass = 'field', labelClass = 'field-label' } = {}) {
    const id = 'om-select-' + (++fieldCount);
    const kit = window.CEUI;
    const matched = options.findIndex(([key]) => key === value);
    let selected = matched < 0 ? 0 : matched;
    const input = el('input', { type: 'hidden', value: options[selected]?.[0] ?? '' });
    const wrap = window.CESite.nodes(kit.tSelect({
        id: id + '-list', label,
        options: options.map(([, text]) => [text, '']),
        value: options[selected]?.[1] ?? '',
    })).firstElementChild;
    const trigger = wrap.querySelector('[data-t-sel-trigger]');
    const list = wrap.querySelector('[data-t-sel-list]');
    const display = wrap.querySelector('[data-t-sel-val]');
    const buttons = [...list.querySelectorAll('[data-t-sel-opt]')];
    trigger.setAttribute('id', id);
    display.setAttribute('id', id + '-value');
    trigger.setAttribute('aria-describedby', id + '-value');
    trigger.disabled = buttons.length === 0;

    const setOpen = (open) => {
        list.hidden = !open;
        trigger.setAttribute('aria-expanded', String(open));
    };
    buttons.forEach((button, index) => {
        button.tabIndex = -1;
        button.setAttribute('aria-selected', String(index === selected));
        button.addEventListener('click', () => {
            if (index !== selected) {
                buttons[selected].setAttribute('aria-selected', 'false');
                selected = index;
                button.setAttribute('aria-selected', 'true');
                input.value = options[index][0];
                display.textContent = options[index][1];
            }
            trigger.focus();
            setOpen(false);
        });
    });
    trigger.addEventListener('click', () => {
        const open = list.hidden && buttons.length > 0;
        setOpen(open);
        if (open) buttons[selected].focus();
    });
    wrap.addEventListener('focusout', (event) => {
        if (!wrap.contains(event.relatedTarget)) setOpen(false);
    });
    wrap.addEventListener('keydown', (event) => {
        if (!buttons.length) return;
        const index = buttons.indexOf(event.target);
        if (event.key === 'Escape' && !list.hidden) {
            event.preventDefault();
            event.stopPropagation();
            trigger.focus();
            setOpen(false);
        } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
            event.preventDefault();
            setOpen(true);
            const step = event.key === 'ArrowDown' ? 1 : -1;
            buttons[index === -1 ? selected : (index + step + buttons.length) % buttons.length].focus();
        } else if (!list.hidden && (event.key === 'Home' || event.key === 'End')) {
            event.preventDefault();
            buttons[event.key === 'Home' ? 0 : buttons.length - 1].focus();
        }
    });

    const box = el('div', { class: fieldClass }, el('label', { class: labelClass, for: id, text: label }), wrap, input);
    return { box, input };
}

export function checkbox(label, checked, attrs) {
    const input = el('input', Object.assign({ type: 'checkbox', class: 'checkbox-input', checked: Boolean(checked) },
        attrs || {}));
    return { box: el('label', { class: 'checkbox' }, input, el('span', { text: label })), input };
}

// ---------- values ----------

// Base64 of a text's exact UTF-8 bytes (the broker's exact-value contract); the byte copy is zeroed.
export function utf8Base64(text) {
    const data = new TextEncoder().encode(text);
    let binary = '';
    for (let i = 0; i < data.length; i += 0x8000) {
        binary += String.fromCharCode.apply(null, data.subarray(i, i + 0x8000));
    }
    data.fill(0);
    return btoa(binary);
}

// Writes text to the device's clipboard. `source` is the text or a promise of it (a value fetched on the click): a
// ClipboardItem made from the promise keeps the click's user activation where a browser needs it; elsewhere the text
// is written when it arrives. True when written, false when the browser refused; the fetch's own error is thrown.
export async function copyText(source) {
    const pending = Promise.resolve(source);
    const clip = typeof navigator !== 'undefined' ? navigator.clipboard : undefined;
    if (!clip) { await pending; return false; }
    if (typeof ClipboardItem === 'function' && typeof clip.write === 'function') {
        try {
            await clip.write([new ClipboardItem({ 'text/plain': pending.then((t) => new Blob([t], { type: 'text/plain' })) })]);
            return true;
        } catch (e) {
            await pending;                      // a refused fetch is the caller's to report
        }
    }
    try {
        await clip.writeText(await pending);
        return true;
    } catch (e) {
        if (!(e instanceof ApiError)) { return false; }
        throw e;
    }
}

// ---------- the copy control (#568): one look and one answer for every copy on every page ----------
// A copy control shows only the copy glyph (an empty, hidden span ui.css draws: never text a reader of the data meets)
// and the title Copy; its accessible name says what it copies. Once the clipboard has really taken the text the glyph is
// a check in the theme's success colour (its badge outline success), a refusal shows a cross in the danger colour
// instead, and after COPY_MS the glyph is back. Meanwhile the node carries data-copied (the hook it always had) or
// data-copy-failed. One persistent, visually hidden polite status says only "Copied" or "Copy failed", never what was
// copied.
export const COPY_MS = 1500;
const COPY_LOOK = { done: ' badge outline success', failed: ' badge outline danger' };
const copyTimers = new WeakMap();
const copyTitles = new WeakMap();

export function copyGlyph(state) {
    return el('span', { class: 'copy-glyph' + (COPY_LOOK[state] || ''), 'aria-hidden': 'true' });
}

// An icon-only copy button: `label` is its accessible name ("Copy the username of Example"); attrs.class adds classes
// to the theme's button of `kind`.
export function copyButton(label, onclick, attrs, kind = 'secondary') {
    const extra = Object.assign({}, attrs || {});
    const cls = 'button' + (kind ? ' ' + kind : '') + ' copy-button' + (extra.class ? ' ' + extra.class : '');
    delete extra.class;
    return el('button', Object.assign({ type: 'button', class: cls, title: 'Copy', 'aria-label': label, onclick }, extra),
        copyGlyph());
}

// An ID or a path shown is inline code that copies (#526 cross-UI rule): a click or Enter copies its exact text, never
// triggering what holds it. The copy glyph starts it (an empty span, so its text stays exactly the value, and no cut
// line trims it) and shows the cue. `shown` is the text when the page shows less than it copies (a grouped hash, an
// id's end); then data-full holds the whole value, for the page to show while the code is hovered or focused, since its
// title is Copy. attrs adds attributes, attrs.class classes after copy-id.
export function copyCode(value, attrs, shown) {
    const text = String(value);
    const extra = Object.assign({}, attrs || {});
    const cls = 'copy-id' + (extra.class ? ' ' + extra.class : '');
    delete extra.class;
    const short = shown !== undefined && shown !== null && String(shown) !== text;
    const node = el('code', Object.assign({ class: cls, tabindex: '0', role: 'button', title: 'Copy', 'aria-label': 'Copy ' + text,
        'data-full': short ? text : undefined }, extra), copyGlyph(), short ? String(shown) : text);
    const copy = async (e) => {
        e.preventDefault();
        e.stopPropagation();
        if (!(await copyFrom(node, text))) { banner('The device refused the copy.'); }
    };
    node.addEventListener('click', copy);
    node.addEventListener('keydown', (e) => { if (e.key === 'Enter' || e.key === ' ') { copy(e); } });
    return node;
}

// The one copy status of the document, mounted empty when this module loads (before any copy, so assistive technology
// already watches it) and found again by its id, however many pages or drawers share the document.
function copyStatus() {
    let live = document.getElementById('copy-status');
    if (!live) {
        live = el('span', { id: 'copy-status', class: 'visually-hidden', role: 'status', 'aria-live': 'polite',
            'aria-atomic': 'true' });
        document.body.append(live);
    }
    return live;
}
if (globalThis.document && document.body) { copyStatus(); }

// A modal dialog (a viewer drawer, aria-modal) hides the rest of the page from assistive technology, so the one status
// moves into the dialog while it is open (`host`) and back to the body when it closes (no host).
export function copyStatusIn(host) {
    const live = copyStatus();
    const place = host || document.body;
    if (live.parentNode !== place) { place.append(live); }
}

// Announces a copy outcome in the document's single visually hidden polite live region.
export function announceCopy(text) {
    copyStatus().textContent = text;
}

// Shows how a copy went on `node` (its glyph, when it holds one), and says it.
export function copyShown(node, ok) {
    const state = ok ? 'done' : 'failed';
    const glyph = node.querySelector('.copy-glyph');
    if (glyph) { glyph.className = 'copy-glyph' + COPY_LOOK[state]; }
    if (!copyTitles.has(node)) {
        copyTitles.set(node, { had: node.hasAttribute('title'), value: node.getAttribute('title') });
    }
    const saved = copyTitles.get(node);
    if (ok) {
        node.setAttribute('title', 'Copied');
    } else if (saved.had) {
        node.setAttribute('title', saved.value);
    } else {
        node.removeAttribute('title');
    }
    node.removeAttribute(ok ? 'data-copy-failed' : 'data-copied');
    node.setAttribute(ok ? 'data-copied' : 'data-copy-failed', '');
    copyStatus().textContent = ok ? 'Copied' : 'Copy failed';
    clearTimeout(copyTimers.get(node));
    copyTimers.set(node, setTimeout(() => {
        copyTimers.delete(node);
        const orig = copyTitles.get(node);
        copyTitles.delete(node);
        node.removeAttribute('data-copied');
        node.removeAttribute('data-copy-failed');
        if (orig) {
            if (orig.had) { node.setAttribute('title', orig.value); }
            else { node.removeAttribute('title'); }
        }
        if (glyph) { glyph.className = 'copy-glyph'; }
    }, COPY_MS));
}

// Copies `source` (the text, or a promise of it: see copyText) and shows the outcome on `node`. True when written,
// false when the browser refused; a fetch's own error is shown as a failed copy and then thrown for its caller.
export async function copyFrom(node, source) {
    copyStatus().textContent = '';
    let ok = false;
    try {
        ok = await copyText(source);
    } catch (e) {
        copyShown(node, false);
        throw e;
    }
    copyShown(node, ok);
    return ok;
}

// The fallback where the clipboard refused: the node's text selected, for the device's own copy.
export function selectText(node) {
    const range = document.createRange();
    range.selectNodeContents(node);
    const selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
}

// #849: a hover or touch tooltip adds information only when it does not merely repeat the control's visible label.
export function normTip(text) {
    return String(text || '').trim().replace(/\s+/g, ' ').toLowerCase();
}

export function visibleLabel(node) {
    if (!node || typeof node.childNodes === 'undefined') { return ''; }
    const parts = [];
    const walk = (item) => {
        for (const child of item.childNodes) {
            if (child.nodeType === 3) {
                parts.push(child.textContent || '');
            } else if (child.nodeType === 1) {
                if (child.hidden || child.classList?.contains('visually-hidden') || child.classList?.contains('vh')) { continue; }
                const style = typeof globalThis.getComputedStyle === 'function' ? globalThis.getComputedStyle(child) : null;
                if (style && (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0'
                    || style.clipPath === 'inset(50%)'
                    || (style.overflow === 'hidden' && (style.width === '0px' || style.height === '0px')))) { continue; }
                walk(child);
            }
        }
    };
    walk(node);
    return normTip(parts.join(' '));
}

export function tipAddsInfo(node, tipText) {
    const tip = normTip(tipText);
    if (!tip) { return false; }
    const shown = visibleLabel(node);
    return !shown || shown !== tip;
}

// SPEC-5.0 scroll reveal (D99): mark the active scroller with data-j3-scrolling for 800 ms after the last scroll event;
// no timers while the page is hidden.
const SCROLL_REVEAL_MS = 800;
export function j3ScrollReveal(root = globalThis.document) {
    if (!root || typeof root.addEventListener !== 'function') { return () => {}; }
    if (root.__j3ScrollRevealBound) { return root.__j3ScrollRevealBound; }
    const timers = new Map();
    const clear = (node) => {
        const id = timers.get(node);
        if (id != null) { clearTimeout(id); timers.delete(node); }
        if (node && node.removeAttribute) { node.removeAttribute('data-j3-scrolling'); }
    };
    const clearAll = () => { for (const node of Array.from(timers.keys())) { clear(node); } };
    const onScroll = (e) => {
        if (globalThis.document && document.hidden) { return; }
        const t = e.target;
        const node = (t === document || t === globalThis.window) ? document.documentElement : (t && t.nodeType === 1 ? t : null);
        if (!node) { return; }
        node.setAttribute('data-j3-scrolling', '');
        const prev = timers.get(node);
        if (prev != null) { clearTimeout(prev); }
        timers.set(node, setTimeout(() => clear(node), SCROLL_REVEAL_MS));
    };
    const onVis = () => { if (globalThis.document && document.hidden) { clearAll(); } };
    root.addEventListener('scroll', onScroll, { capture: true, passive: true });
    if (globalThis.document) { document.addEventListener('visibilitychange', onVis); }
    const stop = () => {
        root.removeEventListener('scroll', onScroll, { capture: true });
        if (globalThis.document) { document.removeEventListener('visibilitychange', onVis); }
        clearAll();
        delete root.__j3ScrollRevealBound;
    };
    root.__j3ScrollRevealBound = stop;
    return stop;
}
if (globalThis.document) { j3ScrollReveal(document); }
