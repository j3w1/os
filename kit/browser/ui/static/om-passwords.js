// The Passwords page adapter (renovation slice S, #785): sign-in waits, logins to save, vault accounts
// (search, one-click copy, timed reveal, history, note, Sync to Infisical, TOTP seed, certificate exceptions,
// bulk sync, CSV import, recently removed, activity), certificates across both partitions, and pending
// Default password proposals.
//
// Security & rendering contract (BUILD-FIDELITY 1.4, 2.31, 2.32):
// - Validated data passes as plain text strings to window.CEUI helpers (never pre-escaped).
// - Nested helper output and static attribute lists pass through CEUI.raw(); addresses through CEUI.url().
// - Kit HTML reaches the DOM solely through window.CESite.nodes(); all other dynamic nodes use DOM APIs and textContent.
// - Copy fetches values on click (no-store POST) and keeps nothing; Reveal clears after 60 s, account switch,
//   popstate, pagehide, suspend or dispose; form secrets clear immediately on submit.
// - Never blanks rendered panels during a refresh.

import { copyFrom, copyGlyph, selectField as sharedSelectField } from './common.js';

const REVEAL_SECONDS = 60;
const SEARCH_DELAY_MS = 200;
const LISTED = 300;
const BULK_BATCH = 5;
const MAX_CSV = 1024 * 1024;
const MAX_HISTORY = 100;
const PROPOSAL_CARDS = 10;
const TREE_LIMIT_MS = 90000;
const NOTE_MS = 60000;
const POLL_MS = 30000;
const PENDING_EVERY_MS = 10000;
const AUTH = ['password', 'sso', 'passkey', 'other'];
const SECTIONS = ['waits', 'offers', 'accounts', 'certs', 'proposals'];
const SECTION_PATH = {
    waits: '/passwords/sign-ins',
    offers: '/passwords/to-save',
    accounts: '/passwords/vault',
    certs: '/passwords/certificates',
    proposals: '/passwords/default',
};
const VALID_TONES = new Set(['ok', 'warn', 'danger', 'info', 'working', 'review', 'neutral', 'queued', 'loading']);
const VALID_BRANDS = new Set(['github', 'telegram', 'claude', 'codex', 'antigravity']);
const VALID_ICONS = new Set(['key', 'plus', 'lock', 'cert', 'clock', 'copy', 'refresh', 'close', 'steps', 'github', 'file', 'up', 'down', 'more', 'sys', 'globe']);

const MESSAGES = {
    conflict: 'The account changed. Review its current details before trying again.',
    unresolved_unknown: 'An earlier write to this account has an unknown outcome. Check the value in the vault, '
        + 'then write again with "I checked" ticked.',
    unknown_outcome: 'The vault did not answer: this write may or may not have been applied. It is recorded as '
        + 'unknown; check it before writing again.',
    interrupted: 'The operation stopped part way. Check the account before trying again.',
    readback_mismatch: 'The vault now holds something other than what was sent. Check it.',
    absent: 'Not there (any more). Refresh.',
    refused: 'Refused: the request was not valid for this account.',
    malformed: 'The stored record is malformed.',
    unavailable: 'The vault is not available now.',
    rate_limited: 'The vault is rate-limiting; try again in a minute.',
    unreachable: 'The controller is not reachable.',
    exists: 'An account already has that folder. Nothing was written.',
    duplicate_value: 'The account already holds that password in its history. Nothing was written.',
    confirmation_required: 'Only you change the Default directly; this request was refused.',
    proposal_expired: 'The proposal expired before you answered; nothing changed.',
    proposal_stale: 'The Default or a password changed since the proposal; nothing changed. The agent can propose again.',
    proposal_used: 'This proposal was already decided.',
    binding_mismatch: 'The proposal is not the one this card showed; nothing was decided. Refresh.',
    too_large: 'The Password Manager store is full: purge removed items with omctl secrets purge, then try again.',
    not_utf8: 'The file is not UTF-8 text; nothing was imported. Export it again as CSV (UTF-8).',
    no_valid_row: 'The file has no row that can be imported; nothing was imported.',
    partial: 'The file did not arrive whole; nothing was imported. Try again.',
    store_missing: 'The Password Manager store is missing; OS does not replace it. Restore it from a backup.',
    store_corrupt: 'The Password Manager store failed its integrity check; OS does not replace it.',
    store_newer: 'The Password Manager store is from a newer release.',
    store_not_initialized: 'The Password Manager is not set up yet: sudo omctl secrets adopt apply.',
    forbidden: 'This page is no longer allowed to act. Reload the page.',
    invalid: 'That request was not valid.',
    no_offer: 'That login is not waiting any more.',
    expired: 'That login waited too long and was not saved.',
    not_found: 'There is no exception for that host any more.',
};

const CERT_MESSAGES = {
    no_certificate_interstitial: 'That tab shows no certificate warning any more.',
    public_host: 'OS never accepts a certificate exception for a public host.',
    address_public: 'That name resolves to an address outside the private ranges, so no certificate exception applies. Nothing was accepted or opened.',
    address_unknown: 'That name does not resolve here, so OS cannot tell that it is on the private network. Nothing was accepted or opened.',
    certificate_unknown: 'The browser reported no certificate for this warning. Reload the tab and look again.',
    unknown_account: 'That account has no origin on this host any more.',
    tab_gone: 'That tab is gone.',
    too_large: 'The account holds the most exceptions it may; revoke one on the Passwords page first.',
    unavailable: 'Not available right now (the vault or the browser engine did not answer).',
    unreachable: 'The controller is not reachable.',
};

const WINDOW_MESSAGES = {
    address_public: 'The certificate exception was recorded, but that name now resolves outside the private ranges; no policy window was opened.',
    address_unknown: 'The certificate exception was recorded, but that name does not resolve here; no policy window was opened.',
};

const SOURCES = {
    import: 'a CSV import', owner: 'you (shell)', owner_ui: 'you (this page)', browser_save: 'a browser save',
    infisical: 'Infisical', adopted: 'Infisical (adopted)', hermes: 'Hermes', admin_agent: 'an admin agent',
    orca_agent: 'an Orca agent', coding_worker: 'a coding worker',
};

const PROPOSERS = {
    hermes: 'Hermes', orca_agent: 'an Orca agent', coding_worker: 'a coding worker',
    admin_agent: 'an admin agent', owner_ui: 'you', owner: 'you',
};

const SYNC_TEXT = {
    unchanged: 'Infisical already matched', added: 'added to Infisical', updated: 'updated in Infisical',
    removed: 'removed from Infisical', unavailable: 'Infisical was not available', rate_limited: 'Infisical is rate-limiting',
    conflict: 'it changed in Infisical during the sync; nothing was overwritten', refused: 'Infisical refused it',
    unknown: 'the outcome is unknown; the next sync compares again before it writes',
};

const SYNC_TONE = { unchanged: 'neutral', added: 'ok', updated: 'ok', removed: 'ok', unknown: 'warn' };

const COUNTS = [
    ['records', 'Records read'], ['rows_valid', 'Valid rows'], ['rows_refused', 'Refused rows'],
    ['accounts_new', 'New accounts'], ['accounts_updated', 'Existing accounts that gain passwords or note text'],
    ['entries_new', 'New passwords'], ['duplicates_skipped', 'Duplicates skipped'], ['notes_added', 'Notes added'],
    ['provisional_defaults', 'New accounts whose Default is not confirmed (several passwords)'],
];

const SITES = [
    ['https', 'https sites'], ['private_http', 'plain http on the LAN'],
    ['public_http', 'public http (kept as text, never filled)'], ['non_web', 'not web addresses (kept as text)'],
    ['invalid', 'invalid addresses (kept as text)'],
];

const KIND = {
    switch: 'change the Default password',
    add_default: 'add a password and make it the Default',
    remove_default: 'remove the Default password',
    confirm_provisional: 'confirm the Default password',
};

const FIELD_WORDS = {
    PASSWORD: 'the password', NOTE: 'the note', TOTP_SEED: 'the TOTP seed',
    USERNAME: 'the username', ACCOUNT: 'the account record',
};

const SUFFIXES = new Set([
    'co.uk', 'org.uk', 'ac.uk', 'gov.uk', 'me.uk', 'ltd.uk', 'plc.uk', 'com.pe', 'org.pe', 'gob.pe',
    'edu.pe', 'net.pe', 'com.cn', 'net.cn', 'org.cn', 'gov.cn', 'edu.cn', 'com.hk', 'com.tw', 'com.sg', 'com.my', 'com.au',
    'net.au', 'org.au', 'co.jp', 'ne.jp', 'or.jp', 'co.kr', 'co.in', 'com.br', 'net.br', 'com.mx', 'com.ar', 'com.co',
    'com.ec', 'com.uy', 'com.bo', 'com.ve', 'cl.cl', 'co.nz', 'org.nz', 'co.za', 'com.tr', 'com.es', 'com.ph', 'co.id',
]);

const ACCOUNT_ID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;

// ---------- adapter boundary validators ----------

function validText(value, max = 240) {
    if (typeof value !== 'string') { return ''; }
    return value.length > max ? value.slice(0, max) : value;
}

function validAccountId(value) {
    return typeof value === 'string' && ACCOUNT_ID_RE.test(value) ? value : '';
}

function validTone(tone) {
    return typeof tone === 'string' && VALID_TONES.has(tone) ? tone : 'neutral';
}

function validIcon(name) {
    return typeof name === 'string' && VALID_ICONS.has(name) ? name : 'key';
}

function validBrand(brand) {
    return typeof brand === 'string' && VALID_BRANDS.has(brand) ? brand : '';
}

function validSection(value) {
    return typeof value === 'string' && SECTIONS.includes(value) ? value : 'waits';
}

function validCount(n) {
    return typeof n === 'number' && Number.isSafeInteger(n) && n >= 0 ? String(n) : '0';
}

// ---------- pure formatters & logic (exported for tests) ----------

class ApiError extends Error {
    constructor(code, status) {
        super(code);
        this.code = code;
        this.status = status;
    }
}

export function message(code, operation) {
    if (code === 'too_large') {
        if (operation === 'import') {
            return 'The file exceeds the import limits (1 MiB, 10,000 records including the header); nothing was imported.';
        }
        if (operation === 'history') {
            return 'This account already holds 100 passwords: remove one first.';
        }
    }
    return MESSAGES[code] || ('Not done (' + code + ').');
}

function pick(obj, ...paths) {
    for (const path of paths) {
        let v = obj;
        for (const part of path.split('.')) {
            v = (v !== null && typeof v === 'object') ? v[part] : undefined;
        }
        if (v !== undefined && v !== null && v !== '') { return v; }
    }
    return undefined;
}

function show(value) {
    if (value === undefined || value === null || value === '') { return '—'; }
    if (typeof value === 'boolean') { return value ? 'yes' : 'no'; }
    if (typeof value === 'object') {
        if (Array.isArray(value)) { return value.length ? value.map(show).join(', ') : 'none'; }
        const name = pick(value, 'state', 'status', 'label', 'name');
        return name !== undefined ? String(name) : JSON.stringify(value);
    }
    return String(value);
}

function principalName(principal) {
    return PROPOSERS[principal] || show(principal);
}

const DAY_MS = 86400000;
const CLOCK = new Intl.DateTimeFormat('en-GB', { hour: '2-digit', minute: '2-digit', hourCycle: 'h23', timeZone: 'Asia/Shanghai' });
const DAY = new Intl.DateTimeFormat('en-CA', { year: 'numeric', month: '2-digit', day: '2-digit', timeZone: 'Asia/Shanghai' });
const WEEKDAY = new Intl.DateTimeFormat('en-US', { weekday: 'short', timeZone: 'Asia/Shanghai' });
const DATE = new Intl.DateTimeFormat('en-US', { month: 'short', day: 'numeric', timeZone: 'Asia/Shanghai' });
const YEAR = new Intl.DateTimeFormat('en-US', { year: 'numeric', timeZone: 'Asia/Shanghai' });

function chinaWhen(ms, now = Date.now(), { year = false } = {}) {
    if (!Number.isFinite(ms) || Math.abs(ms) > 8.64e15) { return ''; }
    const dayStart = (t) => Date.parse(DAY.format(t) + 'T00:00:00+08:00');
    const days = Math.round((dayStart(now) - dayStart(ms)) / DAY_MS);
    if (days === 0) { return CLOCK.format(ms); }
    if (days > 0 && days < 7) { return WEEKDAY.format(ms) + ' ' + CLOCK.format(ms); }
    return DATE.format(ms) + (year && YEAR.format(ms) !== YEAR.format(now) ? ', ' + YEAR.format(ms) : '');
}

function when(value) {
    if (value === undefined || value === null || value === '') { return '—'; }
    const d = typeof value === 'number' ? new Date(value > 1e12 ? value : value * 1000) : new Date(value);
    return isNaN(d.getTime()) ? String(value) : chinaWhen(d.getTime(), Date.now(), { year: true });
}

function shortTime(value) {
    if (value === undefined || value === null || value === '') { return '—'; }
    const d = typeof value === 'number' ? new Date(value > 1e12 ? value : value * 1000) : new Date(value);
    return isNaN(d.getTime()) ? String(value) : chinaWhen(d.getTime(), Date.now(), { year: false });
}

export function siteOf(a) {
    if (a.site) { return a.site; }
    const origin = (a.origins || [])[0];
    try { return origin ? new URL(origin).host : ''; } catch { return origin || ''; }
}

export function syncStateOf(a) {
    const sync = a.sync || {};
    if (a.protected || sync.protected || !sync.marked) { return 'local'; }
    if (sync.state === 'failed') { return 'failed'; }
    if (sync.state === 'pending') { return 'pending'; }
    return 'synced';
}

function isProtectedAccount(a) {
    return Boolean(a && (a.protected || (a.sync && a.sync.protected)));
}

export function syncText(r) {
    if (!r || typeof r !== 'object') { return ''; }
    const parts = [SYNC_TEXT[r.outcome] || show(r.outcome)];
    const changed = r.changed || {};
    const what = (changed.password ? ['password'] : []).concat(Array.isArray(changed.fields) ? changed.fields : []);
    if (r.outcome === 'updated' && what.length) { parts.push('changed: ' + what.join(', ')); }
    const before = (r.versions || {}).before || {};
    const after = (r.versions || {}).after || {};
    const versions = ['PASSWORD', 'ACCOUNT', 'NOTE', 'TOTP_SEED'].filter((k) => before[k] !== after[k] && (before[k] !== undefined || after[k] !== undefined))
        .map((k) => k + ' ' + show(before[k]) + ' → ' + show(after[k]));
    if (versions.length) { parts.push('versions ' + versions.join(', ')); }
    if (Array.isArray(r.history_added) && r.history_added.length) {
        parts.push(r.history_added.length + ' password' + (r.history_added.length === 1 ? '' : 's')
            + ' Infisical held first added to the history');
    }
    if (Array.isArray(r.merged) && r.merged.length) { parts.push('the note edited in Infisical was merged into this one'); }
    if (r.seed_left) {
        parts.push('the TOTP seed Infisical holds for ' + show(r.path) + ' is not the one here, so both stay: '
            + 'set the right one here, or delete TOTP_SEED there');
    }
    if (Array.isArray(r.foreign_keys) && r.foreign_keys.length) { parts.push('left in Infisical: ' + r.foreign_keys.join(', ')); }
    if (r.pending) { parts.push('still pending'); }
    return parts.join('; ') + (r.at ? ' (' + when(r.at) + ')' : '');
}

function syncTone(outcome) {
    return SYNC_TONE[outcome] || (outcome ? 'danger' : 'neutral');
}

export function writeText(done, result) {
    const r = result || {};
    let text = (done || 'Done') + (r.verified ? ', verified' : '') + '.';
    if (r.concurrent_change) { text += ' Someone else changed it at the same time: check it.'; }
    if (r.sync && r.sync.outcome) { text += ' Sync: ' + syncText(r.sync) + '.'; }
    return text;
}

export function changedFields(before, now) {
    const changes = {};
    const was = {
        label: before.label || '', service: before.service || '', username: before.username || '',
        site: before.site || '', origins: before.origins || [], login_url: before.login_url || '',
        auth: before.auth || 'password', idp_account: before.idp_account || '', totp_auto: Boolean(before.totp && before.totp.auto),
    };
    for (const [key, value] of Object.entries(now)) {
        const same = Array.isArray(value) ? JSON.stringify(value) === JSON.stringify(was[key]) : value === was[key];
        if (same || (key === 'service' && value === '')) { continue; }
        changes[key] = (value === '' && ['username', 'site', 'login_url', 'idp_account'].includes(key)) ? null : value;
    }
    return changes;
}

const words = (action) => FIELD_WORDS[action] || String(action || '').replace(/_/g, ' ');

export function auditLine(e) {
    const who = e.principal === 'relay' ? 'you, on Telegram'
        : e.principal === 'controller' ? 'OM Browser for ' + principalName(e.on_behalf)
            : principalName(e.principal);
    const what = {
        'pm.get': () => 'Read ' + words(e.action),
        'pm.fill': () => 'Filled ' + words(e.action),
        'pm.totp': () => 'TOTP code entered',
        'pm.login_result': () => 'Login: ' + words(e.action),
        'pm.write': () => 'Changed: ' + words(e.action),
        'pm.propose': () => 'Default change proposed (' + words(e.action) + ')',
        'pm.confirm': () => 'Default change ' + (e.action === 'decline' ? 'declined' : 'confirmed'),
        'pm.sync': () => 'Sync ' + words(e.action) + (e.sync ? ': ' + e.sync : ''),
        'pm.import': () => 'Import ' + words(e.action),
    }[e.op];
    const channel = e.op === 'pm.confirm' && e.channel === 'ui' && e.principal !== 'relay' ? ' on this page' : '';
    return when(e.at) + ' · ' + (what ? what() : show(e.op)) + ' by ' + who + channel
        + (e.outcome === 'ok' ? '' : ' — ' + show(e.outcome));
}

export function siteName(host) {
    const h = String(host || '').trim().toLowerCase().replace(/\.+$/, '');
    if (!h) { return { word: '', site: '' }; }
    if (h.startsWith('[') || /^\d{1,3}(?:\.\d{1,3}){3}$/.test(h)) { return { word: h, site: h }; }
    const labels = h.split('.').filter(Boolean);
    if (labels.length < 2) { return { word: h, site: h }; }
    const take = labels.length >= 3 && SUFFIXES.has(labels.slice(-2).join('.')) ? 3 : 2;
    return { word: labels[labels.length - take], site: labels.slice(-take).join('.') };
}

function hostOf(value) {
    const text = String(value || '');
    if (text.includes('://')) {
        try { return new URL(text).hostname; } catch { return ''; }
    }
    return text.split('/')[0].replace(/:\d+$/, '');
}

export function pickTab(tabs) {
    const list = Array.isArray(tabs) ? tabs.filter((t) => t && t.tab) : [];
    return list.find((t) => t.active === true) || list[list.length - 1] || null;
}

function usedAt(a) {
    const at = Date.parse((a.last_use || {}).at || '');
    return isNaN(at) ? 0 : at;
}

const byRecent = (a, b) => (usedAt(b) - usedAt(a))
    || String(a.label || a.path || '').localeCompare(String(b.label || b.path || ''), undefined, { sensitivity: 'base' });

export function rankAccounts(list, query, origin) {
    const all = Array.isArray(list) ? list : [];
    const word = String(query || '').trim();
    const needle = word.toLowerCase();
    if (!needle) { return { groups: [{ key: 'all', title: 'All accounts', accounts: all.slice().sort(byRecent) }], others: [] }; }
    const tab = origin ? siteName(hostOf(origin)) : null;
    const site = [], mentions = [], others = [];
    for (const a of all) {
        const origins = Array.isArray(a.origins) ? a.origins : [];
        const fields = [...origins, a.site, a.label, a.service, a.username].filter(Boolean).map((v) => String(v).toLowerCase());
        if (!fields.some((v) => v.includes(needle))) { others.push(a); continue; }
        const exact = Boolean(origin) && origins.includes(origin);
        const same = exact || (tab && tab.site && [...origins, a.site].some((v) => v && siteName(hostOf(v)).site === tab.site));
        if (same) { site.push({ a, rank: exact ? 0 : 1 }); } else { mentions.push(a); }
    }
    site.sort((x, y) => (x.rank - y.rank) || byRecent(x.a, y.a));
    mentions.sort(byRecent);
    others.sort(byRecent);
    const groups = [];
    if (site.length) { groups.push({ key: 'site', title: 'This site · ' + tab.site, accounts: site.map((s) => s.a) }); }
    if (mentions.length) { groups.push({ key: 'mentions', title: 'Mentions ' + word, accounts: mentions }); }
    return { groups, others };
}

function utf8Base64(text) {
    const bytes = new TextEncoder().encode(text);
    let binary = '';
    for (let i = 0; i < bytes.length; i += 0x8000) {
        binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
    }
    return btoa(binary);
}

function readCsrf() {
    const meta = globalThis.document ? document.querySelector('meta[name="om-csrf"]') : null;
    return meta ? meta.content : '';
}

function siteFromOrigin(origin) {
    try { return new URL(origin).host; } catch { return String(origin || ''); }
}

function sentence(text) {
    return text ? text.charAt(0).toUpperCase() + text.slice(1) : '';
}

function folderOf(a) {
    const parts = String(a.path || '').split('/').filter(Boolean);
    return parts[0] || '—';
}

function sitesSummary(a) {
    const origins = Array.isArray(a.origins) ? a.origins : [];
    const primary = siteOf(a);
    if (!primary) { return '—'; }
    return origins.length > 1 ? primary + ' +' + (origins.length - 1) : primary;
}

function changedAt(a) {
    const entries = Array.isArray(a.history) ? a.history : [];
    const latestEntry = entries.length ? entries[entries.length - 1].added_at : null;
    return (a.last_use && a.last_use.at) || latestEntry || null;
}

function retryForFailure(entry) {
    return entry.login_retry?.failed_at === entry.last_login?.at ? entry.login_retry : null;
}

function lastUse(a) {
    const use = a.last_use;
    return use ? 'Last used ' + when(use.at) + ' by ' + principalName(use.principal) : 'Never used';
}

function certWho(by) {
    if (!by || typeof by !== 'object') { return '—'; }
    const name = by.principal === 'controller' && by.on_behalf
        ? 'OM Browser for ' + principalName(by.on_behalf) : principalName(by.principal);
    return by.label ? name + ' (' + show(by.label) + ')' : name;
}

function el(tag, attrs, ...children) {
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

function clear(node) {
    while (node && node.firstChild) { node.removeChild(node.firstChild); }
    return node;
}

function placeNodes(box, items) {
    const wanted = new Set(items);
    for (const child of [...box.children]) { if (!wanted.has(child)) { child.remove(); } }
    let at = box.firstElementChild;
    for (const node of items) {
        if (node === at) { at = at.nextElementSibling; continue; }
        if (node.parentNode === box && typeof box.moveBefore === 'function') {
            try { box.moveBefore(node, at); continue; } catch { /* fall back */ }
        }
        box.insertBefore(node, at);
    }
}

function svgIcon(id, cls, viewBox = '0 0 16 16') {
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('class', cls);
    svg.setAttribute('viewBox', viewBox);
    svg.setAttribute('aria-hidden', 'true');
    const use = document.createElementNS(ns, 'use');
    use.setAttribute('href', '#' + id);
    svg.append(use);
    return svg;
}

function selectText(node) {
    try {
        const range = document.createRange();
        range.selectNodeContents(node);
        const sel = window.getSelection();
        sel.removeAllRanges();
        sel.addRange(range);
    } catch { /* selection unavailable */ }
}

async function busy(node, fn) {
    if (!node) { return fn(); }
    const wasDisabled = node.disabled;
    node.disabled = true;
    node.setAttribute('aria-busy', 'true');
    try {
        return await fn();
    } finally {
        node.removeAttribute('aria-busy');
        if (!wasDisabled) { node.disabled = false; }
    }
}

// ---------- main component & lifecycle ----------

export function mountPasswords(target, props = {}) {
    const C = globalThis.CEUI;
    const nodes = globalThis.CESite?.nodes;
    if (!C) { throw new Error('window.CEUI is required to mount Passwords'); }
    if (typeof nodes !== 'function') { throw new Error('window.CESite.nodes is required to mount Passwords'); }

    const csrf = readCsrf();

    // ---- state ----
    let disposed = false;
    let suspended = false;
    let activeSection = initialSection(props);
    let tree = null;
    let accounts = [];
    let found = null;
    let matched = {};
    let syncFilter = null;
    let listAll = false;
    let selected = null;
    let detailStale = false;
    let waitsList = null;
    let certAccountsList = null;
    let offerNote = null;
    let csvFile = null;
    let preview = null;
    let reading = null;
    let readAgain = null;
    let loadSeq = 0;
    let searchSeq = 0;
    let searchTimer = null;
    let revealTimer = null;
    let revealVersion = 0;
    let certificatesSeq = 0;
    let offersSeq = 0;
    let certTabsSeq = 0;
    let waitsSeq = 0;
    let offersFresh = false;
    let offersLoaded = false;
    let certTabsFresh = false;
    let certTabsLoaded = false;
    let pendingAt = 0;
    let lastPendingCount = null;
    let pollTimer = null;
    let ws = null;
    let wsReconnectTimer = null;
    let wsDelay = 1000;
    let waitsGlyphTone = null;

    const navCounts = { waits: 0, offers: 0, accounts: 0, certWarnings: 0, certExceptions: 0, proposals: 0 };
    const chosen = new Set();
    const lastSync = new Map();
    const cards = new Map();
    const tabButtons = new Map();
    const waitCards = new Map();
    const reviewedForms = new WeakMap();

    // ---- helpers using CEUI + CESite.nodes ----
    const kit = (html) => nodes(html);
    const kIcon = (name, cls = 'ic-sm') => kit(C.ic(validIcon(name), cls));
    const kGlyph = (tone) => kit(C.sg(validTone(tone)));
    const kBadge = (tone, label) => kit(C.badge(validTone(tone), validText(label, 80)));
    const kStatus = (tone, label) => kit(C.st(validTone(tone), validText(label, 80)));
    const kKind = (icon, label, brand = '') => kit(C.kindInline(validIcon(icon), validText(label, 80), validBrand(brand)));

    function alertBox(tone, text, title) {
        const t = validTone(tone);
        const body = el('span', {});
        if (title) {
            body.append(el('strong', { class: 't-h', text: validText(title, 160) }), ' ');
        }
        body.append(el('span', { text: validText(text, 600) }));
        return el('div', { class: 'alert', role: t === 'danger' ? 'alert' : 'status', 'data-tone': t }, kGlyph(t), body);
    }

    function emptyBox(heading, text, tone = 'neutral') {
        return el('div', { class: 'empty inline' },
            el('span', { class: 'eg t-' + validTone(tone) }, kGlyph(tone)),
            el('b', { text: validText(heading, 120) }),
            text ? el('span', { text: validText(text, 300) }) : null);
    }

    function loadingLine(text) {
        return el('div', { class: 'empty inline', role: 'status', 'aria-busy': 'true' },
            kGlyph('loading'),
            el('span', { text: validText(text, 120) }));
    }

    function btn(label, onclick, cls = '', attrs = {}) {
        const extra = Object.assign({ type: 'button', class: ('btn ' + cls).trim(), text: label }, attrs);
        if (onclick) { extra.onclick = onclick; }
        return el('button', extra);
    }

    function textField(label, inputAttrs = {}, help = '') {
        const id = inputAttrs.id || ('pw-f-' + Math.random().toString(36).slice(2, 9));
        const input = el('input', Object.assign({ id, class: 'inp' }, inputAttrs));
        const box = el('label', { class: 'fld', for: id },
            el('span', { text: label }),
            input,
            help ? el('span', { class: 'fld-msg', text: help }) : null);
        return { box, input };
    }

    function textAreaField(label, inputAttrs = {}, help = '') {
        const id = inputAttrs.id || ('pw-ta-' + Math.random().toString(36).slice(2, 9));
        const input = el('textarea', Object.assign({ id, class: 'inp' }, inputAttrs));
        const box = el('label', { class: 'fld', for: id },
            el('span', { text: label }),
            input,
            help ? el('span', { class: 'fld-msg', text: help }) : null);
        return { box, input };
    }

    function selectField(label, options, value) {
        return sharedSelectField(label, options, value, { fieldClass: 'fld', labelClass: '' });
    }

    function checkboxField(label, checked, attrs = {}) {
        const input = el('input', Object.assign({ type: 'checkbox', checked: Boolean(checked) }, attrs));
        const box = el('label', { class: 'cbx' }, input, el('span', { text: label }));
        return { box, input };
    }

    // ---- API ----
    async function api(method, path, body, signal) {
        const init = {
            method,
            credentials: 'same-origin',
            cache: 'no-store',
            redirect: 'error',
            headers: { 'X-OM-CSRF': csrf },
        };
        if (body !== undefined) {
            init.headers['Content-Type'] = 'application/json';
            init.body = JSON.stringify(body);
        }
        if (signal) { init.signal = signal; }
        let response;
        try {
            response = await fetch(path, init);
        } catch {
            throw new ApiError('unreachable', 0);
        }
        if (response.status === 403) {
            showBanner('This page is no longer allowed to act (the session ended or the controller restarted). Reload the page.');
            throw new ApiError('forbidden', 403);
        }
        let doc = null;
        try {
            doc = await response.json();
        } catch {
            throw new ApiError('bad_answer', response.status);
        }
        if (!doc.ok) {
            throw new ApiError(doc.code || 'failed', response.status);
        }
        return doc;
    }

    // ---- DOM shell ----
    const subBarHost = el('div', { 'data-pw-tabs': '' });
    const main = el('main', { class: 'dash', id: 'main', 'aria-label': 'Passwords', tabindex: '-1' });
    const announceNode = el('p', { id: 'announce', class: 'vh', role: 'status', 'aria-live': 'polite' });
    const bannerNode = el('div', { id: 'banner', hidden: true });

    // Section 1: Sign-ins (waits) — waits heading, note and cards only (v3.2.5 item 11; no Vault status or removal gate here)
    const waitsHeadingCount = el('span', { text: ' Sign-in waits' });
    const waitsHeadingGlyph = el('span', { 'data-pw-waits-glyph': '' });
    const waitsUpdating = el('span', { class: 'hd-r', text: 'oldest first' });
    const waitsNote = el('p', {
        class: 'fld-msg pw-waits-note',
        text: "An agent's sign-in is paused on you. One click answers it here; the Telegram card for the same request settles too.",
    });
    const waitsListBox = el('div', { id: 'waits-list', class: 'wait-scroll' });
    const waitsTabPanel = el('section', { id: 'waits', role: 'tabpanel', 'aria-labelledby': 'waits-title', class: 'wait-panel', 'data-d32-group': 'pw' },
        el('div', { class: 'panel-hd' },
            el('span', { id: 'waits-title', class: 'hd-l' }, el('span', {}, waitsHeadingGlyph, waitsHeadingCount)),
            waitsUpdating),
        waitsNote,
        waitsListBox);

    const noticesBox = el('div', { id: 'notices', class: 'col' });

    // Section 2: Logins to save (offers)
    const offersStatusBox = el('div', { id: 'offers-status', role: 'status' });
    const offersListBox = el('div', { id: 'offers-list' });
    const offersUpdating = el('span', { class: 'hd-r', text: 'from OM Browser' });
    const offersTabPanel = el('section', { id: 'offers', role: 'tabpanel', 'aria-labelledby': 'offers-title', class: 'panel', hidden: true },
        el('div', { class: 'panel-hd' },
            el('span', { id: 'offers-title', class: 'hd-l' }, kIcon('plus', 'ic-sm'), el('span', { text: 'Logins to save' })),
            offersUpdating),
        el('div', { class: 'panel-body' },
            el('p', { class: 'fld-msg', text: 'A login you typed that worked, as the OM Browser extension saw it. Update adds the password to history; Save as Default also makes it the Default.' }),
            offersStatusBox,
            offersListBox));

    // Section 3: Vault (accounts)
    const accountsSummary = el('span', { id: 'accounts-summary', class: 'hd-r', 'data-vault-summary': '' });
    const syncFilterBtns = [
        ['synced', 'Synced', 'ok'],
        ['pending', 'Sync pending', 'info'],
        ['failed', 'Sync failed', 'danger'],
        ['local', 'Local only', 'neutral'],
    ].map(([key, word, tone]) => {
        const countEl = el('b', { class: 't-h', text: '0' });
        const b = el('button', {
            type: 'button',
            class: 'chip',
            'data-sync-filter': key,
            'aria-pressed': 'false',
            onclick: () => {
                syncFilter = syncFilter === key ? null : key;
                renderList();
            },
        }, kGlyph(tone), el('span', { text: word }), countEl);
        return { key, btn: b, countEl };
    });
    const syncFiltersBox = el('div', { id: 'sync-filters', class: 'kit-row', role: 'group', 'aria-label': 'Show accounts by sync state' },
        ...syncFilterBtns.map((x) => x.btn));

    const searchInput = el('input', {
        id: 'q', class: 'inp', type: 'search',
        placeholder: 'Find: site, label, username, folder or note',
        'aria-label': 'Find accounts', 'aria-describedby': 'search-status',
        autocomplete: 'off', spellcheck: 'false', autocapitalize: 'off', enterkeyhint: 'search',
    });
    const searchClearBtn = btn('Clear', () => { searchInput.value = ''; search(); searchInput.focus(); }, 'ghost sm', { id: 'q-clear', 'aria-label': 'Clear the search' });
    const searchStatusNode = el('p', { id: 'search-status', class: 'fld-msg', role: 'status' });
    const addBtn = btn('Add account', () => addForm(), 'pri', { id: 'add' });
    const importOpenBtn = btn('Import CSV', () => toggleSection(importSection, importOpenBtn), '', { id: 'import-open', 'aria-expanded': 'false', 'aria-controls': 'import' });
    const removedOpenBtn = btn('Recently removed', () => toggleSection(removedSection, removedOpenBtn, loadRemoved), '', { id: 'removed-open', 'aria-expanded': 'false', 'aria-controls': 'removed' });
    const selectShownBtn = btn('Select all shown', () => { for (const a of filteredRows()) { chosen.add(a.id); } renderList(); renderBulk(); }, 'ghost', { id: 'select-shown' });
    const refreshBtn = btn('Refresh', () => { hideReveal(); load({ replace: true }); }, 'ghost', { id: 'refresh' });

    const csvInput = el('input', { id: 'csv', type: 'file', accept: '.csv,text/csv', class: 'vh' });
    const csvStatus = el('span', { id: 'csv-status', text: 'No file chosen' });
    const csvZone = el('div', { id: 'csv-zone', class: 'drop-zone' },
        csvInput,
        el('label', { class: 'btn', for: 'csv', text: 'Choose a CSV file' }),
        csvStatus,
        el('span', { text: 'or drop it here' }));
    const importResultBox = el('div', { id: 'import-result', 'aria-live': 'polite' });
    const importSection = el('section', { id: 'import', class: 'panel', 'aria-labelledby': 'import-title', hidden: true },
        el('div', { class: 'panel-hd' }, el('span', { id: 'import-title', class: 'hd-l', text: 'Import a CSV export' })),
        el('div', { class: 'panel-body' },
            el('p', { class: 'fld-msg', text: 'A CSV with the columns name,url,username,password,note, as Microsoft Edge or Chrome exports it. Preview first: nothing changes until you apply exactly that file.' }),
            csvZone,
            el('div', { class: 'kit-row' },
                btn('Preview', (ev) => previewCsv(ev.currentTarget), 'pri', { id: 'csv-preview' }),
                btn('Close', () => { pickCsv(null); toggleSection(importSection, importOpenBtn); }, 'ghost', { id: 'csv-close' })),
            importResultBox));

    const removedListBox = el('div', { id: 'removed-list', class: 'col' });
    const removedSection = el('section', { id: 'removed', class: 'panel', 'aria-labelledby': 'removed-title', hidden: true },
        el('div', { class: 'panel-hd' }, el('span', { id: 'removed-title', class: 'hd-l', text: 'Recently removed' })),
        el('div', { class: 'panel-body' },
            el('p', { class: 'fld-msg', text: 'Removed accounts and passwords stay restorable for 30 days. A restored password comes back into the history, never as the Default.' }),
            removedListBox));

    const bulkCountNode = el('span', { id: 'bulk-count', class: 't-b' });
    const bulkOnBtn = btn('Sync on', () => bulkSync('on'), '', { id: 'bulk-on' });
    const bulkOffBtn = btn('Sync off', () => bulkSync('off'), '', { id: 'bulk-off' });
    const bulkNowBtn = btn('Sync now', () => bulkSync('now'), '', { id: 'bulk-now' });
    const bulkClearBtn = btn('Select none', () => { chosen.clear(); renderList(); renderBulk(); }, 'ghost', { id: 'bulk-clear' });
    const bulkBar = el('div', { id: 'bulk', class: 'kit-row', role: 'group', 'aria-label': 'Selected accounts', hidden: true },
        bulkCountNode, bulkOnBtn, bulkOffBtn, bulkNowBtn, bulkClearBtn);
    const bulkResultsBox = el('div', { id: 'bulk-results', 'aria-live': 'polite' });

    const accountsBox = el('div', { id: 'accounts', class: 'tbl-wrap t-scroll' });
    const detailBox = el('section', { id: 'detail', class: 'panel', 'aria-label': 'Account', tabindex: '-1' });

    const accountsTabPanel = el('section', { id: 'accounts-section', role: 'tabpanel', 'aria-labelledby': 'accounts-title', class: 'col', hidden: true },
        el('div', { class: 'panel' },
            el('div', { class: 'panel-hd' },
                el('span', { id: 'accounts-title', class: 'hd-l' }, kIcon('lock', 'ic-sm'), el('span', { text: 'Accounts' })),
                accountsSummary),
            el('div', { class: 'panel-body' },
                noticesBox,
                syncFiltersBox,
                el('div', { class: 'tbar', role: 'toolbar', 'aria-label': 'Accounts' },
                    el('div', { class: 'tbar-g tbar-views' }, searchInput, searchClearBtn),
                    el('div', { class: 'tbar-g tbar-acts' }, addBtn, importOpenBtn),
                    el('div', { class: 'tbar-g' }, removedOpenBtn),
                    el('div', { class: 'tbar-g' }, selectShownBtn, refreshBtn)),
                searchStatusNode,
                bulkBar,
                bulkResultsBox)),
        importSection,
        removedSection,
        el('div', { class: 'pair-row wide-left' },
            el('div', { class: 'panel' }, accountsBox),
            detailBox));

    // Section 4: Certificates (certs)
    const certTabsStatusBox = el('div', { id: 'cert-tabs-status', role: 'status' });
    const certTabsBox = el('div', { id: 'cert-tabs', class: 'col' });
    const certOutcomeBox = el('div', { id: 'cert-outcome', role: 'status' });
    const certsListBox = el('div', { id: 'certificates-list', class: 'col' });
    const certsTabPanel = el('section', { id: 'certificates', role: 'tabpanel', 'aria-labelledby': 'certificates-title', class: 'panel', hidden: true },
        el('div', { class: 'panel-hd' },
            el('span', { id: 'certificates-title', class: 'hd-l' }, kIcon('cert', 'ic-sm'), el('span', { text: 'Certificates' })),
            el('span', { class: 'hd-r' }, btn('Refresh certificates', () => { loadCertTabs(); loadCertificates(); }, 'ghost sm', { id: 'certificates-open' }))),
        el('div', { class: 'panel-body' },
            el('p', { class: 'fld-msg', text: 'A device on your network with a self-signed certificate: accept exactly that certificate for the account whose origins hold its private host. A public host gets no offer.' }),
            certTabsStatusBox,
            certTabsBox,
            certOutcomeBox,
            certsListBox));

    // Section 5: Default changes (proposals)
    const proposalCardsBox = el('div', { id: 'proposal-cards', class: 'col' });
    const proposalsTabPanel = el('section', { id: 'proposals', role: 'tabpanel', 'aria-labelledby': 'proposals-title', class: 'panel', hidden: true },
        el('div', { class: 'panel-hd' },
            el('span', { id: 'proposals-title', class: 'hd-l' }, kIcon('clock', 'ic-sm'), el('span', { text: 'Default changes waiting for you' })),
            el('span', { class: 'hd-r', text: 'only ' + (window.CEUI?.deployment?.owner || 'owner') + ' can confirm' })),
        el('div', { class: 'panel-body' }, proposalCardsBox));

    main.append(announceNode, bannerNode, waitsTabPanel, offersTabPanel, accountsTabPanel, certsTabPanel, proposalsTabPanel);

    const panelsBySection = {
        waits: waitsTabPanel,
        offers: offersTabPanel,
        accounts: accountsTabPanel,
        certs: certsTabPanel,
        proposals: proposalsTabPanel,
    };

    if (target && target.hasAttribute && target.hasAttribute('data-om-mount') && target.parentNode) {
        target.replaceWith(subBarHost, main);
    } else if (target) {
        clear(target);
        target.append(subBarHost, main);
    }

    function wantedAccountId() {
        const params = new URLSearchParams(globalThis.location ? location.search : '');
        const path = globalThis.location?.pathname || '';
        const prefix = '/passwords/accounts/';
        return (path.startsWith(prefix) ? validAccountId(path.slice(prefix.length))
            : validAccountId(params.get('account'))) || null;
    }

    function initialSection(p) {
        if (wantedAccountId()) { return 'accounts'; }
        const section = SECTIONS.find(key => SECTION_PATH[key] === globalThis.location?.pathname);
        if (section) { return section; }
        return validSection(p && p.section);
    }

    function showBanner(text) {
        clear(bannerNode);
        if (text) {
            bannerNode.append(alertBox('danger', text));
            bannerNode.hidden = false;
        } else {
            bannerNode.hidden = true;
        }
    }

    function announce(text) {
        announceNode.textContent = text;
    }

    function byId(id) {
        return accounts.find((a) => a.id === id) || (found || []).find((a) => a.id === id) || null;
    }

    function idpName(a) {
        if (!a || !a.idp_account) { return ''; }
        const idp = byId(a.idp_account);
        return idp ? (idp.label || idp.path) : a.idp_account;
    }

    function accountPath(path) {
        if (globalThis.history && typeof history.pushState === 'function') {
            history.pushState(null, '', path);
        }
    }

    function isWideVault() {
        return globalThis.matchMedia ? matchMedia('(min-width: 900px)').matches : (globalThis.innerWidth || 0) >= 900;
    }

    function defaultVaultAccount() {
        return activeSection === 'accounts' && isWideVault() ? filteredRows()[0] || null : null;
    }

    function switchSection(section) {
        activeSection = validSection(section);
        for (const [key, panel] of Object.entries(panelsBySection)) {
            panel.hidden = key !== activeSection;
        }
        renderTabs();
    }

    function navigateSection(section) {
        const targetSection = validSection(section);
        if (targetSection !== activeSection) {
            switchSection(targetSection);
            const first = selected || detailBox.querySelector('form') ? null : defaultVaultAccount();
            if (first) { select(first, false); }
        }
        accountPath(SECTION_PATH[targetSection]);
    }

    function renderTabs() {
        const signIns = navCounts.waits;
        const proposals = navCounts.proposals;
        const status = [
            signIns && signIns + (signIns === 1 ? ' sign-in' : ' sign-ins'),
            proposals && proposals + (proposals === 1 ? ' proposal' : ' proposals'),
        ].filter(Boolean).join(' · ');
        window.CESite.setStatus(main, {
            subject: 'key',
            status: status || 'nothing waiting',
            tone: signIns || proposals ? 'warn' : 'ok',
        });
        const tabs = [
            ['waits', 'Sign-ins', 'key', validCount(navCounts.waits), navCounts.waits > 0 ? 'has-wait' : ''],
            ['offers', 'To save', 'plus', validCount(navCounts.offers)],
            ['accounts', 'Vault', 'lock', validCount(navCounts.accounts)],
            ['certs', 'Certificates', 'cert', validCount(navCounts.certWarnings + navCounts.certExceptions), navCounts.certWarnings > 0 ? 'has-wait' : ''],
            ['proposals', 'Default', 'clock', validCount(navCounts.proposals), navCounts.proposals > 0 ? 'has-wait' : ''],
        ];
        if (!tabButtons.size) {
            const frag = kit(C.tabStrip('Passwords sections', tabs, activeSection, 'China time'));
            const buttons = frag.querySelectorAll('.sub-tab');
            buttons.forEach((b, idx) => {
                const key = tabs[idx][0];
                b.dataset.pwTab = key;
                tabButtons.set(key, b);
                b.addEventListener('click', () => {
                    if (key === activeSection) { return; }
                    navigateSection(key);
                    b.focus();
                });
            });
            clear(subBarHost).append(frag);
            return;
        }
        for (const [key, label, , countStr, cls = ''] of tabs) {
            const b = tabButtons.get(key);
            if (!b) { continue; }
            const sel = activeSection === key ? 'true' : 'false';
            if (b.getAttribute('aria-selected') !== sel) { b.setAttribute('aria-selected', sel); }
            const ariaLabel = label + ', ' + countStr;
            if (b.getAttribute('aria-label') !== ariaLabel) { b.setAttribute('aria-label', ariaLabel); }
            const cnt = b.querySelector('.cnt');
            if (cnt) {
                if (cnt.textContent !== countStr) { cnt.textContent = countStr; }
                const wantCls = ('cnt ' + cls).trim();
                if (cnt.className !== wantCls) { cnt.className = wantCls; }
            }
        }
    }

    // ---------- tree loading (single-flight, never blank on refresh) ----------

    function load(options) {
        if (suspended || disposed) { return Promise.resolve(undefined); }
        const replace = Boolean(options && options.replace) && reading !== null
            && Date.now() - reading.since >= TREE_LIMIT_MS;
        if (reading && !replace) {
            if (!readAgain) {
                let resolve;
                const promise = new Promise((r) => { resolve = r; });
                readAgain = { promise, resolve };
            }
            return readAgain.promise;
        }
        if (replace) { reading.abort.abort(); }
        const read = { since: Date.now(), abort: new AbortController() };
        const timer = setTimeout(() => read.abort.abort('timeout'), TREE_LIMIT_MS);
        read.done = readTree(read.abort.signal).then((value) => value, () => undefined);
        reading = read;
        read.done.then(() => {
            clearTimeout(timer);
            if (reading !== read) { return; }
            reading = null;
            const waiting = readAgain;
            readAgain = null;
            if (waiting) { waiting.resolve(load()); }
        });
        if (replace && readAgain) {
            const waiting = readAgain;
            readAgain = null;
            waiting.resolve(read.done);
        }
        return read.done;
    }

    function dropReads() {
        if (reading) { reading.abort.abort(); }
        reading = null;
        const waiting = readAgain;
        readAgain = null;
        if (waiting) { waiting.resolve(undefined); }
    }

    async function readTree(signal) {
        if (suspended || disposed) { return; }
        const seq = ++loadSeq;
        if (!tree && !accountsBox.childNodes.length) {
            accountsBox.append(loadingLine('Loading…'));
        }
        try {
            const doc = await api('GET', '/api/pm/tree', undefined, signal);
            if (seq !== loadSeq || disposed) { return; }
            tree = doc.tree || {};
            accounts = Array.isArray(tree.accounts) ? tree.accounts : [];
        } catch (e) {
            if (seq !== loadSeq || disposed) { return; }
            const why = signal?.aborted && signal.reason === 'timeout'
                ? 'The Password Manager did not answer within ' + TREE_LIMIT_MS / 1000 + ' seconds. Refresh to try again.'
                : message(e.code);
            if (!tree) {
                clear(accountsBox).append(alertBox('danger', why, 'The Password Manager could not be read'));
            } else {
                showBanner('The Password Manager could not be read. ' + why);
            }
            if (selected) { markDetailStale('This account view could not be refreshed.'); }
            return;
        }
        showBanner('');
        navCounts.accounts = accounts.length;
        renderNotices();
        renderProposals();
        renderPageWaits(waitsList, { fromTree: true });
        if (searchInput.value.trim()) { await search(); } else { renderList(); }
        if (seq !== loadSeq || disposed) { return; }
        const wanted = wantedAccountId();
        const again = wanted ? byId(wanted) : selected ? byId(selected.id) : defaultVaultAccount();
        const editing = Boolean(detailBox.querySelector('form'));
        if (editing && selected) {
            if (!again || JSON.stringify(again) !== JSON.stringify(selected)) { markDetailStale('This account changed.'); }
        } else if (!editing && (again || selected)) {
            const same = again && selected && !detailStale && JSON.stringify(again) === JSON.stringify(selected);
            if (!same) { select(again || null, false); }
        } else if (!detailBox.childNodes.length) {
            renderDetail(null);
        }
        for (const id of chosen) { if (!byId(id)) { chosen.delete(id); } }
        renderBulk();
        renderTabs();
        return true;
    }

    function blocked(account) {
        const open = (tree && Array.isArray(tree.unresolved_writes)) ? tree.unresolved_writes : [];
        return open.some((w) => Array.isArray(w.accounts) && w.accounts.includes(account.path));
    }

    function renderNotices() {
        const box = clear(noticesBox);
        if (!tree) { return; }
        const open = Array.isArray(tree.unresolved_writes) ? tree.unresolved_writes : [];
        if (open.length) {
            const lines = open.map((w) => show(w.status) + ': ' + show(w.action) + (w.field ? ' ' + w.field : '') + ' on '
                + show(w.accounts) + ' at ' + when(w.time) + (w.step ? ' (step ' + w.step + ')' : ''));
            box.append(alertBox('warn', lines.join('; ') + '. Check each in the vault, then write again with "I checked" ticked.',
                'Writes whose outcome is not known yet (unknown or interrupted)'));
        }
        const partial = Array.isArray(tree.partial_reasons) ? tree.partial_reasons : [];
        if (partial.length) {
            box.append(alertBox('warn', partial.map((r) => (String(r.reason || '').startsWith('adoption_')
                ? 'the accounts from Infisical are not all adopted yet (' + String(r.reason).slice(9) + '): sudo omctl secrets adopt apply'
                : show(r.reason)) + (r.path ? ' ' + r.path : '')).join('; ') + '.', 'Partial listing'));
        }
        if (tree.dev_retry_unavailable) {
            box.append(alertBox('warn', 'Refresh to check development password retries.'));
        }
        if (tree.dev_login_failures?.length) {
            const list = el('div', { class: 'col' });
            for (const account of tree.dev_login_failures) {
                for (const entry of account.history || []) {
                    const state = retryForFailure(entry)?.state || 'none';
                    list.append(el('div', { class: 'kit-row' },
                        el('span', { text: account.label + ' · ' + entry.id + ' · failed ' + when(entry.last_login?.at) }),
                        state === 'allowed' ? kBadge('info', 'One retry allowed')
                            : state === 'consumed' ? kBadge('neutral', 'Retry used')
                                : btn('Allow one retry', (ev) => allowRetry(account, entry, ev.currentTarget))));
                }
            }
            box.append(el('div', { class: 'drw-sec' }, el('h3', { class: 'eyebrow', text: 'Development password retries' }), list));
        }
        const source = tree.source || {};
        const backup = tree.backup || {};
        const pending = backup.pending_changes;
        const showCount = typeof pending === 'number' && (pending > 0 || (pending === 0 && backup.backup_warning));
        box.append(el('p', {
            class: 'fld-msg',
            text: 'Local store' + (source.generation !== undefined ? ', generation ' + source.generation : '')
                + ', read ' + when(tree.fetched_at)
                + (showCount ? '. ' + pending + ' change' + (pending === 1 ? '' : 's') + ' not backed up yet.' : '.')
                + (backup.backup_warning ? ' ' + backup.backup_warning : ''),
        }));
    }

    // ---------- sign-in waits (Tab 1) ----------

    async function loadWaits() {
        if (suspended || disposed) { return; }
        const seq = ++waitsSeq;
        try {
            const doc = await api('GET', '/api/auth/waits');
            if (seq !== waitsSeq || disposed) { return; }
            renderPageWaits(doc.waits || []);
        } catch (e) {
            if (seq !== waitsSeq || disposed) { return; }
            if (waitsList === null) {
                waitCards.clear();
                clear(waitsListBox).append(alertBox('danger', message(e.code), 'Sign-in waits could not be read'));
            }
        }
    }

    function renderPageWaits(waits, { fromTree = false } = {}) {
        if (!fromTree) { waitsList = Array.isArray(waits) ? waits : []; }
        const list = Array.isArray(waitsList) ? waitsList : [];
        const activeWaits = list.filter((w) => (w.state || 'pending') === 'pending');
        const pendingProposals = (tree && Array.isArray(tree.proposals))
            ? tree.proposals.filter((p) => p.state === 'pending') : [];
        navCounts.waits = activeWaits.length;
        const totalWaiting = activeWaits.length + pendingProposals.length;

        const tone = totalWaiting > 0 ? 'warn' : 'ok';
        if (tone !== waitsGlyphTone) {
            waitsGlyphTone = tone;
            clear(waitsHeadingGlyph).append(kGlyph(tone));
        }
        const ownerName = window.CEUI?.deployment?.owner || 'owner';
        const headingText = totalWaiting > 0
            ? ' ' + totalWaiting + ' waiting on ' + ownerName
            : ' Nothing waiting on ' + ownerName;
        if (waitsHeadingCount.textContent !== headingText) {
            waitsHeadingCount.textContent = headingText;
        }
        renderTabs();

        if (fromTree && waitsList === null && !pendingProposals.length && waitsListBox.childNodes.length) {
            return;
        }
        const used = new Set();
        const items = [];
        if (!list.length && !pendingProposals.length) {
            let empty = waitCards.get('empty');
            if (!empty) {
                empty = { node: emptyBox('No sign-in waits', 'When an agent pauses for a 2FA code or approval, it shows here.', 'ok'), sig: 'empty' };
                waitCards.set('empty', empty);
            }
            used.add('empty');
            items.push(empty.node);
        } else {
            const tabHref = C.url('/browser');
            let first = true;
            for (let idx = 0; idx < list.length; idx++) {
                const w = list[idx];
                const id = pick(w, 'request_id');
                const kind = pick(w, 'kind');
                const state = pick(w, 'state') || 'pending';
                const pending = state === 'pending';
                const serviceLabel = show(pick(w, 'service_label') || '');
                const isGitHub = /github/i.test(serviceLabel);
                const who = [pick(w, 'service_label'), pick(w, 'account_label')].filter(Boolean).map(show).join(' · ') || 'Sign-in';
                const task = pick(w, 'task_label');
                const expires = pick(w, 'expires_at');
                const timeText = (expires ? shortTime(expires) : state) + (first && pending ? ' · oldest' : '');
                first = false;

                const key = id ? 'w:' + id : 'w:idx:' + idx;
                const sig = JSON.stringify([id ?? null, kind ?? null, state, serviceLabel, who, task ?? null, tabHref]);
                let entry = waitCards.get(key);
                if (!entry || entry.sig !== sig) {
                    const whenEl = el('span', { class: 'wt-when', text: timeText });
                    const card = el('article', {
                        class: 'wait-card',
                        'aria-label': (kind === 'code' ? 'Code wait: ' : 'Approval wait: ') + who,
                    },
                    el('div', { class: 'wait-card-top' },
                        isGitHub
                            ? kKind('github', 'GitHub · ' + (kind === 'code' ? '2FA code' : 'Approval'), 'github')
                            : el('span', { class: 'kind-inline' }, kIcon('key', 'ic-xs'),
                                kit(C.esc((serviceLabel || 'Sign-in') + ' · ' + (kind === 'code' ? 'Code' : kind === 'approval' ? 'Approval' : show(kind))))),
                        whenEl),
                    el('div', { class: 'wait-card-title' }, kit(C.esc(who))),
                    el('div', { class: 'wait-card-meta', text: task ? show(task) : 'An agent is waiting at the sign-in page.' }));

                    if (kind === 'code' && pending && id) {
                        const input = el('input', {
                            type: 'text', class: 'inp code6', inputmode: 'numeric',
                            autocomplete: 'one-time-code', maxlength: '256', spellcheck: 'false',
                            placeholder: '······', 'aria-label': 'Code',
                        });
                        const result = el('span', { class: 'fld-msg', role: 'status' });
                        const submit = isGitHub
                            ? el('button', { type: 'submit', class: 'brand-btn', 'data-identity': 'github' },
                                kIcon('github', 'ic-sm'), el('span', { text: 'Submit to GitHub' }))
                            : el('button', { type: 'submit', class: 'btn pri', text: 'Send code' });
                        const form = el('form', {
                            class: 'code-row',
                            onsubmit: async (e) => {
                                e.preventDefault();
                                let value = input.value;
                                input.value = '';
                                if (!value) { return; }
                                await busy(submit, async () => {
                                    try {
                                        const answer = await api('POST', '/api/auth/submit', { request_id: id, value });
                                        result.textContent = 'Sent: ' + show(pick(answer.result || {}, 'state') || 'accepted');
                                    } catch (err) {
                                        result.textContent = 'Not accepted (' + err.code + ').';
                                    } finally {
                                        value = null;
                                    }
                                });
                            },
                        }, input, submit, result);
                        input.addEventListener('focus', () => requestAnimationFrame(keepCodeVisible));
                        input.addEventListener('blur', () => main.style.removeProperty('--pw-viewport-inset'));
                        card.append(form);
                    } else if (pending) {
                        card.append(el('div', { class: 'code-row' },
                            el('a', { class: 'wait-act', href: tabHref, text: 'Open the tab' }),
                            el('span', { class: 'fld-msg', text: 'Answer in Telegram or take control in the tab.' })));
                    }
                    entry = { node: card, sig, whenEl };
                    waitCards.set(key, entry);
                } else if (entry.whenEl && entry.whenEl.textContent !== timeText) {
                    entry.whenEl.textContent = timeText;
                }
                used.add(key);
                items.push(entry.node);
            }
            for (const p of pendingProposals.slice(0, PROPOSAL_CARDS)) {
                const label = show(p.account && p.account.label);
                const whenText = shortTime(p.created_at || p.expires_at);
                const key = 'p:' + p.id;
                const sig = JSON.stringify([p.id, label]);
                let entry = waitCards.get(key);
                if (!entry || entry.sig !== sig) {
                    const whenEl = el('span', { class: 'wt-when', text: whenText });
                    const card = el('article', { class: 'wait-card', 'aria-label': 'Default password proposal for ' + label },
                        el('div', { class: 'wait-card-top' },
                            kKind('steps', 'Owner step · Default change'),
                            whenEl),
                        el('div', { class: 'wait-card-title', text: 'Review the Default password proposal' + (label && label !== '—' ? ' · ' + label : '') }),
                        el('div', { class: 'wait-card-meta', text: 'Only ' + (window.CEUI?.deployment?.owner || 'owner') + ' can confirm a Default change.' }),
                        el('button', {
                            type: 'button', class: 'wait-act',
                            onclick: () => {
                                navigateSection('proposals');
                                tabButtons.get('proposals')?.focus();
                            },
                        }, kIcon('steps', 'ic-sm'), el('span', { text: 'Open proposal' })));
                    entry = { node: card, sig, whenEl };
                    waitCards.set(key, entry);
                } else if (entry.whenEl && entry.whenEl.textContent !== whenText) {
                    entry.whenEl.textContent = whenText;
                }
                used.add(key);
                items.push(entry.node);
            }
        }
        for (const key of [...waitCards.keys()]) { if (!used.has(key)) { waitCards.delete(key); } }
        placeNodes(waitsListBox, items);
    }

    // ---------- pending Default proposals (Tab 5) ----------

    function renderProposals() {
        const pending = (tree && Array.isArray(tree.proposals)) ? tree.proposals.filter((p) => p.state === 'pending') : [];
        navCounts.proposals = pending.length;
        renderTabs();
        const visible = pending.slice(0, PROPOSAL_CARDS);
        const remaining = proposalCardsBox.querySelector('#proposal-remaining');
        if (remaining) { remaining.remove(); }
        for (const [id] of cards) {
            if (!visible.some((p) => p.id === id)) { dropCard(id); }
        }
        if (!pending.length && !cards.size) {
            clear(proposalCardsBox).append(emptyBox('No pending Default changes',
                'When an agent asks to change a Default password, it shows here and, when delivered, in Telegram.', 'ok'));
            return;
        }
        if (!cards.size) { clear(proposalCardsBox); }
        for (const p of visible) {
            if (!cards.has(p.id)) {
                const card = {
                    node: el('article', { class: 'panel', 'aria-label': 'Default change for ' + show(p.account && p.account.label) }),
                    values: [], decided: false, failed: false, loading: false,
                };
                cards.set(p.id, card);
                proposalCardsBox.append(card.node);
                fillCard(p, card);
            } else if (cards.get(p.id).failed) {
                fillCard(p, cards.get(p.id));
            }
        }
        if (pending.length > visible.length) {
            proposalCardsBox.append(el('p', {
                id: 'proposal-remaining', class: 'fld-msg', role: 'status',
                text: 'Showing ' + visible.length + ' of ' + pending.length + ' pending Default changes. '
                    + (pending.length - visible.length) + ' more waiting; answer these to see the next ones. Nothing was removed.',
            }));
        }
    }

    function dropCard(id) {
        const card = cards.get(id);
        if (!card) { return; }
        for (const node of card.values) { node.textContent = ''; }
        card.node.remove();
        cards.delete(id);
    }

    function clearCardValues() {
        for (const card of cards.values()) {
            for (const node of card.values) { node.textContent = ''; }
        }
    }

    async function fillCard(p, card) {
        if (card.loading || cards.get(p.id) !== card) { return; }
        card.loading = true;
        card.failed = false;
        for (const value of card.values) { value.textContent = ''; }
        card.values = [];
        const node = card.node;
        clear(node).append(loadingLine('Reading the proposal…'));
        let doc;
        try {
            doc = await api('POST', '/api/pm/proposal', { proposal: p.id });
        } catch (e) {
            if (cards.get(p.id) !== card) { return; }
            card.failed = true;
            clear(node).append(el('div', { class: 'panel-body' },
                alertBox('danger', message(e.code), 'This proposal could not be read'),
                btn('Retry', () => fillCard(p, card))));
            return;
        } finally {
            card.loading = false;
        }
        if (cards.get(p.id) !== card) { doc = null; return; }
        const view = doc.proposal || p;
        if (view.state !== 'pending') { doc = null; dropCard(p.id); return; }
        const account = view.account || {};
        const shown = byId(account.id) || {};
        const site = account.site || siteOf(shown);
        const makeSecret = (side) => {
            const code = el('code', { class: 't-h', text: side.value });
            card.values.push(code);
            return code;
        };
        const facts = el('dl', { class: 'col' },
            el('div', { class: 'data-row' }, el('dt', { class: 't-m', text: 'Account' }),
                el('dd', { text: show(account.label) + (site ? ' — ' + site : '') + (account.username ? ', user ' + account.username : '') })),
            el('div', { class: 'data-row' }, el('dt', { class: 't-m', text: 'Old (current Default)' }),
                el('dd', {}, doc.old ? makeSecret(doc.old) : '—',
                    shown.default_confirmed === false ? el('span', { class: 'fld-msg', text: ' (provisional Default, not confirmed)' }) : null)),
            el('div', { class: 'data-row' }, el('dt', { class: 't-m', text: 'New (proposed Default)' }),
                el('dd', {}, doc.new ? (doc.old && doc.new.entry === doc.old.entry
                    ? el('span', { text: 'the same password, confirmed as the Default' })
                    : makeSecret(doc.new))
                    : el('span', { text: '(none: the account keeps no password)' }))),
            el('div', { class: 'data-row' }, el('dt', { class: 't-m', text: 'Expires' }), el('dd', { text: when(view.expires_at) })));

        const result = el('div', { role: 'status' });
        const decide = (decision) => async () => {
            try {
                const answer = await api('POST', '/api/pm/confirm', {
                    proposal: p.id, decision, account: account.id,
                    old_entry: view.old_entry, new_entry: view.new_entry === undefined ? null : view.new_entry,
                });
                card.decided = true;
                for (const b of actions.querySelectorAll('button')) { b.disabled = true; }
                for (const code of card.values) { code.textContent = '(hidden: decided)'; }
                const state = (answer.result || {}).state;
                clear(result).append(state === 'applied'
                    ? alertBox('ok', 'The Default of ' + show(account.label) + ' is now the new password.'
                        + ((answer.result || {}).sync === 'pending' ? ' Sync to Infisical follows.' : ''), 'Confirmed')
                    : alertBox('neutral', 'Nothing changed. The agent is told you declined.', 'Declined'));
                announce(state === 'applied' ? 'Default change confirmed.' : 'Default change declined.');
                setTimeout(() => { if (!disposed && !suspended) { load(); } }, 1500);
            } catch (e) {
                clear(result).append(alertBox('danger', message(e.code), 'Not decided'));
            }
        };
        const yes = btn('Confirm', null, 'pri', { 'aria-label': 'Confirm the Default change for ' + show(account.label) });
        const no = btn('Decline', null, '', { 'aria-label': 'Decline the Default change for ' + show(account.label) });
        yes.addEventListener('click', () => busy(yes, decide('confirm')));
        no.addEventListener('click', () => busy(no, decide('decline')));
        const actions = el('div', { class: 'kit-row' }, yes, no);
        clear(node).append(
            el('div', { class: 'panel-hd' },
                el('span', { class: 'hd-l', text: sentence(principalName((view.proposer || {}).principal)) + ' asks to ' + (KIND[view.kind] || 'change the Default password') })),
            el('div', { class: 'panel-body' },
                facts,
                el('p', { class: 'fld-msg', text: 'Confirm only if you asked for this and both passwords are right. You can also answer OS\'s Telegram message when it was delivered; the first answer decides.' }),
                actions, result));
        doc = null;
    }

    // ---------- logins to save (Tab 2) ----------

    function currentOfferNote() {
        return offerNote && Date.now() < offerNote.until ? offerNote : null;
    }

    async function loadOffers() {
        if (suspended || disposed) { return; }
        const seq = ++offersSeq;
        if (!offersLoaded && !offersStatusBox.childNodes.length) {
            offersStatusBox.append(loadingLine('Reading logins to save…'));
        }
        try {
            const doc = await api('GET', '/api/pm/offers');
            if (seq !== offersSeq || disposed) { return; }
            offersFresh = offersLoaded = true;
            clear(offersStatusBox);
            const offers = doc.offers || [];
            navCounts.offers = offers.length;
            renderTabs();
            renderOffers(offers, doc.accounts_unread);
        } catch (e) {
            if (seq !== offersSeq || disposed) { return; }
            offersFresh = false;
            for (const node of offersListBox.querySelectorAll('button, input, select, textarea')) { node.disabled = true; }
            clear(offersStatusBox).append(
                alertBox('danger', 'Logins to save could not be read. ' + message(e.code)
                    + (offersLoaded ? ' Earlier data is stale; its actions are disabled until a read succeeds.' : ' Retry to read them.')),
                btn('Retry', loadOffers));
        }
    }

    function renderOffers(offers, accountsUnread) {
        clear(offersListBox);
        const note = currentOfferNote();
        if (note && !offers.some((o) => o.offer_id === note.offer_id)) {
            offersListBox.append(alertBox(note.tone, note.text));
        }
        if (!offers.length) {
            offersListBox.append(emptyBox('No logins to save', 'Logins saved from OM Browser appear here.', 'ok'));
            return;
        }
        if (accountsUnread) {
            offersListBox.append(alertBox('warn', 'The Password Manager could not be read (' + accountsUnread + '): only a new account is offered.'));
        }
        const tbody = el('tbody', { role: 'rowgroup' });
        for (const o of offers) { tbody.append(offerRow(o)); }
        offersListBox.append(el('div', { class: 'tbl-wrap t-scroll' },
            el('table', { class: 'tbl pw-offers-tbl', role: 'table' },
                el('thead', { role: 'rowgroup' }, el('tr', { role: 'row' },
                    el('th', { scope: 'col', role: 'columnheader', text: 'Site' }),
                    el('th', { scope: 'col', role: 'columnheader', text: 'Username' }),
                    el('th', { scope: 'col', role: 'columnheader', text: 'Seen' }),
                    el('th', { scope: 'col', role: 'columnheader', text: 'Matches account' }),
                    el('th', { scope: 'col', role: 'columnheader' }, el('span', { class: 'vh', text: 'Actions' })))),
                tbody)));
    }

    function offerRow(o) {
        const result = el('div', { role: 'status' });
        const note = currentOfferNote();
        if (note && note.offer_id === o.offer_id) { result.append(alertBox(note.tone, note.text)); }
        const matches = o.update || [];
        const tr = el('tr', { role: 'row' });
        const act = async (path, body, done) => {
            if (!offersFresh) { return; }
            for (const b of tr.querySelectorAll('button')) { b.disabled = true; }
            try {
                const doc = await api('POST', path, body);
                const out = doc.result && doc.result.outcome;
                offerNote = out === 'unknown'
                    ? { text: 'OS could not confirm whether it was saved: check the account in the Password Manager before saving again.', tone: 'warn' }
                    : { text: done, tone: 'ok' };
            } catch (e) {
                const text = e.code === 'conflict'
                    ? 'The password changed since this list was read. Review the updated matches before trying again.'
                    : message(e.code);
                offerNote = { text, tone: 'danger' };
            }
            Object.assign(offerNote, { offer_id: o.offer_id, until: Date.now() + NOTE_MS });
            clear(result).append(alertBox(offerNote.tone, offerNote.text));
            await loadOffers();
        };
        const actions = el('div', { class: 'kit-row' });
        if (o.state !== 'open') {
            actions.append(alertBox('warn', show(o.note || o.state)));
        } else {
            for (const a of matches) {
                const update = { offer_id: o.offer_id, account: a.account_id, expected_version: a.password_version };
                actions.append(
                    btn(matches.length === 1 ? 'Update' : 'Update ' + show(a.label),
                        () => act('/api/pm/offers/save', update, 'Updated ' + show(a.label) + '.'), '',
                        { 'aria-label': 'Update ' + show(a.label) }),
                    btn(matches.length === 1 ? 'Save as Default' : 'Save as Default in ' + show(a.label),
                        () => act('/api/pm/offers/save', Object.assign({ default: true }, update), 'Saved as the Default of ' + show(a.label) + '.'), 'pri',
                        { 'aria-label': 'Save as Default in ' + show(a.label) }));
            }
            const pathInput = el('input', { class: 'inp', value: (o.create || {}).path || '', autocomplete: 'off', spellcheck: 'false', autocapitalize: 'off', 'aria-label': 'Folder' });
            const labelInput = el('input', { class: 'inp', value: (o.create || {}).label || '', autocomplete: 'off', spellcheck: 'false', maxlength: '120', 'aria-label': 'Label' });
            const fields = el('div', { class: 'kit-row', hidden: true }, pathInput, labelInput);
            actions.append(
                btn('Save as new account', () => {
                    if (!pathInput.value.trim() || !labelInput.value.trim()) { fields.hidden = false; pathInput.focus(); return; }
                    act('/api/pm/offers/save', { offer_id: o.offer_id, new: { path: pathInput.value.trim(), label: labelInput.value.trim() } }, 'Saved as a new account.');
                }, 'pri'),
                fields);
        }
        actions.append(btn('Dismiss', () => act('/api/pm/offers/dismiss', { offer_id: o.offer_id }, 'Dismissed.'), 'ghost'));
        tr.append(
            el('td', { class: 't-h', role: 'cell', text: siteFromOrigin(o.frame_origin) }),
            el('td', { role: 'cell', text: o.username ? o.username : 'no username' }),
            el('td', { class: 't-m', role: 'cell', text: when(o.since) }),
            el('td', { class: matches.length ? '' : 't-m', role: 'cell', text: matches.length ? matches.map((a) => show(a.label)).join(', ') : 'no account yet' }),
            el('td', { class: 'pw-col-act', role: 'cell' }, actions, result));
        return tr;
    }

    // ---------- vault list & search (Tab 3) ----------

    function scheduleSearch() {
        clearTimeout(searchTimer);
        searchTimer = setTimeout(search, SEARCH_DELAY_MS);
    }

    async function search() {
        const query = searchInput.value.trim();
        const seq = ++searchSeq;
        if (!query) {
            found = null;
            matched = {};
            searchInput.removeAttribute('aria-busy');
            searchStatusNode.textContent = '';
            renderList();
            return;
        }
        searchInput.setAttribute('aria-busy', 'true');
        try {
            const doc = await api('POST', '/api/pm/search', { query });
            if (seq !== searchSeq || disposed) { return; }
            found = Array.isArray(doc.accounts) ? doc.accounts : [];
            matched = doc.matched || {};
            searchStatusNode.textContent = found.length + (found.length === 1 ? ' account matches.' : ' accounts match.');
        } catch (e) {
            if (seq !== searchSeq || disposed) { return; }
            found = [];
            matched = {};
            searchStatusNode.textContent = 'The search failed: ' + message(e.code);
        } finally {
            if (seq === searchSeq) { searchInput.removeAttribute('aria-busy'); }
        }
        renderList();
    }

    function filteredRows() {
        const base = found || accounts;
        return syncFilter ? base.filter((a) => syncStateOf(a) === syncFilter) : base;
    }

    function renderSyncSummary(baseRows) {
        const counts = { synced: 0, pending: 0, failed: 0, local: 0 };
        const folders = new Set();
        for (const a of baseRows) {
            counts[syncStateOf(a)]++;
            const f = folderOf(a);
            if (f && f !== '—') { folders.add(f); }
        }
        const syncedOn = counts.synced + counts.pending + counts.failed;
        accountsSummary.textContent = baseRows.length + (baseRows.length === 1 ? ' vault item' : ' vault items')
            + ' · ' + folders.size + (folders.size === 1 ? ' folder' : ' folders')
            + ' · sync to Infisical on for ' + syncedOn;
        for (const item of syncFilterBtns) {
            item.countEl.textContent = String(counts[item.key] || 0);
            item.btn.setAttribute('aria-pressed', String(syncFilter === item.key));
        }
    }

    function syncSwitchControl(a) {
        const state = syncStateOf(a);
        const prot = isProtectedAccount(a);
        const on = state !== 'local';
        const word = { synced: 'Synced', pending: 'Sync pending', failed: 'Sync failed', local: 'Local only' }[state];
        const tone = { synced: 'ok', pending: 'info', failed: 'danger', local: 'neutral' }[state];
        const toggle = el('button', {
            type: 'button',
            class: 'sw t-' + tone,
            role: 'switch',
            'aria-checked': String(on),
            disabled: prot,
            'aria-label': 'Sync ' + (a.label || a.path) + ' to Infisical',
            'data-sync': state,
        },
        el('span', { class: 't-sw-track', 'aria-hidden': 'true' }, el('span', { class: 't-sw-thumb' })),
        el('span', { class: 't-sw-st', text: word }));
        if (!prot) {
            toggle.addEventListener('click', (ev) => {
                ev.stopPropagation();
                if (staleDetailAction(toggle)) { return; }
                busy(toggle, () => runSync(a, on ? 'off' : 'on'));
            });
        }
        return toggle;
    }

    function copyUsernameBtn(a) {
        const name = a.label || a.path;
        const prot = isProtectedAccount(a);
        const idp = !a.username ? idpName(a) : '';
        const disabled = prot || !a.username;
        const label = prot ? 'Copy the username of ' + name + ': protected provider key, no copy'
            : idp ? 'Copy the username of ' + name + ': none, it signs in through ' + idp
                : 'Copy the username of ' + name;
        const tip = prot ? 'Protected: no copy' : idp ? 'No username: signs in through ' + idp : a.username ? 'Copy username' : 'No username';
        return el('button', {
            type: 'button', class: 'btn ibtn sm', disabled, 'aria-label': label, 'data-tip': tip,
            onclick: async (ev) => {
                const node = ev.currentTarget;
                if (staleDetailAction(node)) { return; }
                const ok = await copyFrom(node, a.username);
                if (!ok) { refusedCopy(node, 'The browser refused the clipboard. Copy the username shown on the page.'); }
            },
        }, kIcon('copy', 'ic-xs'));
    }

    function copyPasswordBtn(a, entry) {
        const name = a.label || a.path;
        const prot = isProtectedAccount(a);
        const disabled = prot || (!entry && !a.default);
        const label = prot ? 'Copy the Default password of ' + name + ': protected provider key, no copy'
            : (entry ? 'Copy this password of ' : 'Copy the Default password of ') + name;
        const tip = prot ? 'Protected: no copy' : disabled ? 'No saved password' : 'Copy password';
        return el('button', {
            type: 'button', class: 'btn ibtn sm', disabled, 'aria-label': label, 'data-tip': tip,
            onclick: (ev) => copyValue(ev.currentTarget, { account: a.id, field: 'PASSWORD', ...(entry ? { entry } : {}) }),
        }, kIcon('key', 'ic-xs'));
    }

    function refusedCopy(node, text) {
        const box = node.closest('td, section, .panel-body') || noticesBox;
        const note = alertBox('warn', text);
        note.removeAttribute('role');
        box.append(note);
        setTimeout(() => note.remove(), 6000);
    }

    async function copyValue(node, request) {
        if (staleDetailAction(node)) { return; }
        try {
            const done = await busy(node, () => copyFrom(node, api('POST', '/api/pm/value', request).then(doc => {
                if (staleDetailAction(node)) { throw new ApiError('conflict'); }
                return doc.value;
            })));
            if (staleDetailAction(node)) { node.disabled = true; }
            if (!done) { refusedCopy(node, 'The browser refused the clipboard: use Reveal instead.'); }
        } catch (e) {
            refusedCopy(node, message(e.code));
        } finally {
            if (staleDetailAction(node)) { node.disabled = true; }
        }
    }

    function renderList() {
        const base = found || accounts;
        renderSyncSummary(base);
        const rows = filteredRows();
        const visible = listAll ? rows : rows.slice(0, LISTED);
        clear(accountsBox);
        if (!rows.length) {
            accountsBox.append(syncFilter
                ? emptyBox('No accounts in this sync state', 'Choose the active sync filter chip again to show all accounts.')
                : found ? emptyBox('No account matches', 'Search covers label, site, username, folder and notes.')
                    : emptyBox('No accounts yet', 'Add one, or import a CSV export from your browser.'));
            return;
        }
        const tbody = el('tbody', { role: 'rowgroup' });
        for (const a of visible) { tbody.append(accountRow(a)); }
        accountsBox.append(el('table', { class: 'tbl pw-accounts-tbl', role: 'table' },
            el('thead', { role: 'rowgroup' }, el('tr', { role: 'row' },
                el('th', { scope: 'col', role: 'columnheader' }, el('span', { class: 'vh', text: 'Select' })),
                el('th', { scope: 'col', role: 'columnheader', text: 'Account' }),
                el('th', { scope: 'col', role: 'columnheader', text: 'Username' }),
                el('th', { scope: 'col', role: 'columnheader', class: 'pw-hide-sm', text: 'Sites' }),
                el('th', { scope: 'col', role: 'columnheader', class: 'pw-hide-sm', text: 'Folder' }),
                el('th', { scope: 'col', role: 'columnheader', text: 'Sync' }),
                el('th', { scope: 'col', role: 'columnheader', class: 'pw-hide-sm', text: 'Changed' }),
                el('th', { scope: 'col', role: 'columnheader' }, el('span', { class: 'vh', text: 'Copy' })))),
            tbody));
        if (!listAll && rows.length > LISTED) {
            accountsBox.append(el('div', { class: 'panel-body' },
                btn('Show all ' + rows.length + ' accounts', () => { listAll = true; renderList(); })));
        }
    }

    function accountRow(a) {
        const pickBox = checkboxField('Select ' + (a.label || a.path), chosen.has(a.id));
        pickBox.box.lastChild.className = 'vh';
        pickBox.input.addEventListener('change', () => {
            if (pickBox.input.checked) { chosen.add(a.id); } else { chosen.delete(a.id); }
            renderBulk();
        });
        const isSel = Boolean(selected && selected.id === a.id);
        const safeId = validAccountId(a.id);
        const openLink = el('a', {
            class: 't-h',
            href: C.url(safeId ? '/passwords/accounts/' + safeId : SECTION_PATH.accounts),
            'aria-current': isSel ? 'page' : null,
            onclick: (e) => {
                if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) { return; }
                e.preventDefault();
                select(a, true);
            },
            'data-tip': a.path && a.path !== a.label ? a.path : null,
        }, kit(C.esc(a.label || a.path)));
        const fields = matched[a.id] || [];
        const prot = isProtectedAccount(a);
        const idp = idpName(a);
        const userText = prot ? 'provider key · protected'
            : a.username ? a.username
                : idp ? 'signs in through ' + idp : '—';
        const badges = [
            a.default_confirmed === false ? kBadge('warn', 'Default not confirmed') : null,
            fields.length ? kBadge('info', 'matched: ' + fields.join(', ')) : null,
            blocked(a) ? kBadge('warn', 'unknown write') : null,
        ].filter(Boolean);
        return el('tr', { role: 'row', 'aria-selected': isSel ? 'true' : null },
            el('td', { class: 'pw-col-chk', role: 'cell' }, pickBox.box),
            el('td', { class: 'pw-col-name', role: 'cell' },
                el('span', { class: 'kit-row' }, prot ? kIcon('lock', 'ic-xs') : null, openLink),
                badges.length ? el('div', { class: 'kit-row' }, ...badges) : null),
            el('td', { class: 't-m pw-col-user', role: 'cell', text: userText }),
            el('td', { class: 'pw-hide-sm', role: 'cell', text: sitesSummary(a) }),
            el('td', { class: 'pw-hide-sm', role: 'cell', text: folderOf(a) }),
            el('td', { class: 'pw-col-sync', role: 'cell' }, syncSwitchControl(a)),
            el('td', { class: 't-m pw-hide-sm', role: 'cell', text: shortTime(changedAt(a)) }),
            el('td', { class: 'pw-col-copy', role: 'cell' }, el('div', { class: 'kit-row' }, copyUsernameBtn(a), copyPasswordBtn(a))));
    }

    // ---------- one account detail ----------

    function defaultStatusNode(a) {
        const count = (a.history || []).length;
        if (!a.default) { return kBadge('neutral', 'No password'); }
        if (a.default_confirmed === false) { return kBadge('warn', 'Default not confirmed'); }
        return kBadge('ok', count > 1 ? 'Default · ' + count + ' passwords' : 'Default');
    }

    function syncStatusNode(a) {
        const sync = a.sync || {};
        if (!sync.marked) { return kBadge('neutral', 'Local only'); }
        if (sync.state === 'failed') { return kBadge('danger', 'Sync failed' + (sync.last && sync.last.outcome ? ': ' + sync.last.outcome : '')); }
        if (sync.state === 'pending') { return kBadge('info', 'Sync pending'); }
        return kBadge('ok', 'Synced');
    }

    function select(account, push) {
        hideReveal();
        closeForm(false);
        selected = account;
        if (push && account) {
            const safeId = validAccountId(account.id);
            accountPath(safeId ? '/passwords/accounts/' + safeId : SECTION_PATH.accounts);
        }
        renderList();
        renderDetail(account);
        if (push && account) {
            detailBox.focus({ preventScroll: true });
        }
    }

    function markDetailStale(reason) {
        detailStale = true;
        hideReveal();
        const status = detailBox.querySelector('#detail-stale');
        if (status) {
            clear(status).append(alertBox('warn', reason + ' The details are stale; value actions are disabled. '
                + 'Your draft keeps its opening revision. Finish or cancel the form to refresh the details.'));
        }
        for (const node of detailBox.querySelectorAll('button')) {
            if (!node.closest('form') && !node.hasAttribute('data-draft-action')) { node.disabled = true; }
        }
    }

    function staleDetailAction(node) {
        return detailStale && Boolean(node && node.closest('#detail'));
    }

    function refreshDetailAfterEditing() {
        if (!selected || !detailStale || detailBox.querySelector('form')) { return; }
        if (tree) { select(byId(selected.id), false); } else { load(); }
    }

    function detailSection(title, ...children) {
        return el('section', { class: 'drw-sec' },
            el('h3', { class: 'eyebrow', text: title }),
            ...children);
    }

    function renderDetail(account) {
        detailStale = false;
        const box = clear(detailBox);
        if (!account) {
            box.append(emptyBox('Choose an account', 'Its passwords, note, sync and activity show here.'));
            return;
        }
        const staleBox = el('div', { id: 'detail-stale', role: 'status' });
        const outcomeBox = el('div', { id: 'outcome', role: 'status' });
        const revealDefault = el('div', { id: 'reveal-default', class: 'pm-reveal', hidden: true });

        const facts = el('dl', { class: 'col' });
        const addFact = (name, val) => facts.append(el('div', { class: 'data-row' },
            el('dt', { class: 't-m', text: name }),
            el('dd', {}, val instanceof Node ? val : el('span', { text: show(val) }))));
        addFact('Site', siteOf(account) || '—');
        if ((account.origins || []).length) { addFact('Fills on', account.origins.join(', ')); }
        addFact('Username', el('span', { class: 'kit-row' }, el('span', { text: account.username || '—' }), copyUsernameBtn(account)));
        addFact('Default', el('span', { class: 'kit-row' },
            defaultStatusNode(account),
            copyPasswordBtn(account, null),
            account.default ? btn('Reveal', () => reveal(account, account.default, revealDefault), 'ghost sm',
                { 'aria-label': 'Reveal the Default password of ' + (account.label || account.path) }) : null));
        if (account.login_url) { addFact('Login page', account.login_url); }
        addFact('Sign-in', account.auth);
        if (account.idp_account) {
            const idp = byId(account.idp_account);
            addFact('Signs in through', idp ? idp.label + ' (' + idp.path + ')' : account.idp_account);
        }
        addFact('Last use', lastUse(account));

        const certsBox = el('div', { class: 'col pw-certificate-exceptions' });
        renderCertExceptions(certsBox, account, () => load());

        const activityBox = el('div', {}, loadingLine('Reading the activity…'));

        const body = el('div', { class: 'panel-body' },
            el('p', { class: 'fld-msg', text: account.path }),
            blocked(account) ? alertBox('warn', 'A write to this account has an unknown outcome. Check it in the vault before writing again.') : null,
            staleBox,
            outcomeBox,
            detailSection('Sign-in', facts, revealDefault),
            historySection(account),
            noteSection(account),
            syncSection(account),
            totpSection(account),
            detailSection('Certificate exceptions', certsBox),
            detailSection('Account',
                el('div', { class: 'kit-row' },
                    btn('Edit details', () => recordForm(account)),
                    btn('Move', () => moveForm(account)),
                    btn('Remove account…', () => removeAccountForm(account), 'danger')),
                el('div', { id: 'account-form', class: 'pm-form' })),
            detailSection('Activity', activityBox));

        box.append(
            el('div', { class: 'panel-hd' },
                el('h2', { id: 'detail-title', class: 'hd-l' }, kit(C.esc(account.label || account.path))),
                el('span', { class: 'hd-r' }, syncSwitchControl(account))),
            body);
        loadActivity(account, activityBox);
    }

    function historySection(account) {
        const list = el('div', { class: 'col' });
        const entries = account.history || [];
        if (!entries.length) { list.append(el('p', { class: 'fld-msg', text: 'No password yet.' })); }
        for (const e of entries) {
            const reveals = el('div', { class: 'pm-reveal', hidden: true });
            const isDefault = e.id === account.default;
            const failed = Boolean(e.last_login && e.last_login.outcome === 'failure' && e.last_login.at);
            const retry = failed ? retryForFailure(e) : null;
            const retryState = retry ? retry.state : 'none';
            const meta = ['from ' + (SOURCES[e.source] || show(e.source)), 'added ' + when(e.added_at)];
            if (e.last_login) { meta.push('last login ' + when(e.last_login.at) + ': ' + show(e.last_login.outcome)); }
            list.append(el('div', { class: 'data-row' },
                el('div', { class: 'kit-row' },
                    isDefault ? kBadge(account.default_confirmed === false ? 'warn' : 'ok',
                        account.default_confirmed === false ? 'Default not confirmed' : 'Default') : kBadge('neutral', 'History'),
                    failed && retryState === 'allowed' ? kBadge('info', 'One retry allowed') : null,
                    failed && retryState === 'consumed' ? kBadge('neutral', 'Retry used') : null,
                    el('span', { class: 'fld-msg', text: meta.join(' · ') })),
                el('div', { class: 'kit-row' },
                    copyPasswordBtn(account, e.id),
                    btn('Reveal', () => reveal(account, e.id, reveals), 'ghost sm', { 'aria-label': 'Reveal this password' }),
                    !isDefault || account.default_confirmed === false
                        ? btn(isDefault ? 'Confirm as Default' : 'Make default', (ev) => makeDefault(account, e, ev.currentTarget), 'sm') : null,
                    failed && retryState === 'none'
                        ? btn('Allow one retry', (ev) => allowRetry(account, e, ev.currentTarget), 'sm', { 'aria-label': 'Allow one retry for this failed password' }) : null,
                    btn('Remove', () => removeEntry(account, e), 'danger sm', { 'aria-label': 'Remove this password' })),
                reveals));
        }
        return detailSection('Passwords', list,
            el('div', { class: 'kit-row' }, btn('Add a password', () => addPasswordForm(account))),
            el('div', { id: 'history-form', class: 'pm-form' }));
    }

    async function allowRetry(account, entry, node) {
        if (staleDetailAction(node)) { return; }
        const retry = retryForFailure(entry);
        await busy(node, () => write({
            action: 'allow_retry', account: account.id, entry: entry.id, failed_at: entry.last_login.at,
            ...(retry && retry.id ? { failure_id: retry.id } : {}),
        }, 'One retry allowed for that failed password'));
    }

    async function makeDefault(account, entry, node) {
        await busy(node, () => write({
            action: 'set_default', account: account.id, entry: entry.id, expected_version: account.revision,
        }, 'The Default is now that password'));
    }

    function removeEntry(account, entry) {
        const box = formBox('history');
        const others = (account.history || []).filter((e) => e.id !== entry.id);
        const isDefault = entry.id === account.default;
        const intro = el('p', {
            class: 'fld-msg',
            text: isDefault
                ? (others.length ? 'This is the Default. Choose the password that becomes the Default:'
                    : 'This is the account\'s only password: the account keeps no password.')
                : 'The password goes to Recently removed for 30 days.',
        });
        const successor = isDefault && others.length
            ? selectField('New Default', others.map((e) => [e.id, 'from ' + (SOURCES[e.source] || show(e.source)) + ', added ' + when(e.added_at)]), others[others.length - 1].id)
            : null;
        const form = el('form', {
            class: 'gate',
            onsubmit: (ev) => {
                ev.preventDefault();
                write({
                    action: 'remove_entry', account: account.id, entry: entry.id,
                    ...(successor ? { successor: successor.input.value } : {}), expected_version: account.revision,
                }, 'Password removed (restorable for 30 days)', form);
            },
        }, el('h4', { class: 't-h', text: 'Remove a password' }), intro, successor ? successor.box : null,
        el('div', { class: 'kit-row' },
            el('button', { type: 'submit', class: 'btn danger', text: 'Remove' }),
            btn('Cancel', () => closeForm(), 'ghost')));
        box.append(form);
    }

    function addPasswordForm(account) {
        const box = formBox('history');
        const first = textField('New password', { type: 'password', autocomplete: 'new-password', required: true });
        const second = textField('Again', { type: 'password', autocomplete: 'new-password', required: true });
        const asDefault = checkboxField('Make it the Default', !account.default, { name: 'as_default' });
        if (!account.default) { asDefault.input.disabled = true; }
        const form = el('form', {
            class: 'gate',
            onsubmit: async (ev) => {
                ev.preventDefault();
                let a = first.input.value;
                let b = second.input.value;
                first.input.value = '';
                second.input.value = '';
                if (a !== b) { a = b = null; outcome('danger', 'The two entries differ; nothing was sent.'); return; }
                let encoded = utf8Base64(a);
                a = b = null;
                const current = reviewedForms.get(form) || account;
                const request = {
                    action: 'add_entry', account: account.id, value_b64: encoded, expected_version: account.revision,
                    ...(asDefault.input.checked && current.default ? { as_default: true } : {}),
                };
                encoded = null;
                const sent = write(request, asDefault.input.checked || !current.default ? 'Password added as the Default' : 'Password added to the history', form);
                request.value_b64 = null;
                await sent;
            },
        }, first.box, second.box, asDefault.box,
        el('div', { class: 'kit-row' }, el('button', { type: 'submit', class: 'btn pri', text: 'Save' }), btn('Cancel', () => closeForm(), 'ghost')));
        box.append(form);
        first.input.focus();
    }

    // ---------- reveal ----------

    function hideReveal() {
        revealVersion++;
        clearTimeout(revealTimer);
        for (const box of main.querySelectorAll('.pm-reveal')) {
            clear(box);
            box.hidden = true;
        }
    }

    async function reveal(account, entry, box, field) {
        if (selected === account && detailStale) { return; }
        hideReveal();
        const version = revealVersion;
        const what = field === 'TOTP_SEED' ? 'TOTP seed' : field === 'NOTE' ? 'Note' : 'Password';
        let value = null;
        try {
            value = (await api('POST', '/api/pm/value', {
                account: account.id, field: field || 'PASSWORD', ...(entry && !field ? { entry } : {}),
            })).value;
        } catch (e) {
            outcome('danger', message(e.code));
            return;
        }
        if (version !== revealVersion || suspended || disposed || !box || selected !== account || detailStale) { value = null; return; }
        const code = el('code', { class: 't-h', text: value });
        value = null;
        const selectedHint = el('span', { class: 'fld-msg', text: 'Selected: copy it', hidden: true });
        const copy = el('button', {
            type: 'button', class: 'btn sm',
            'aria-label': 'Copy the ' + (field === 'TOTP_SEED' ? 'TOTP seed' : what.toLowerCase()) + ' of ' + (account.label || account.path),
            onclick: async event => {
                const ok = await copyFrom(event.currentTarget, code.textContent);
                if (ok) { selectedHint.hidden = true; return; }
                selectText(code);
                selectedHint.hidden = false;
            },
        }, kIcon('copy', 'ic-xs'), el('span', { text: 'Copy' }));
        box.append(el('div', { class: 'kit-row' },
            el('span', { class: 'fld-msg', text: what + ', shown once:' }),
            code, copy, selectedHint, btn('Hide', hideReveal, 'ghost sm'),
            el('span', { class: 'fld-msg', text: 'Hidden after ' + REVEAL_SECONDS + ' s or when you leave.' })));
        box.hidden = false;
        revealTimer = setTimeout(hideReveal, REVEAL_SECONDS * 1000);
    }

    // ---------- note ----------

    function noteSection(account) {
        const editor = el('div', { class: 'pm-note-editor' });
        return detailSection('Note',
            el('p', { class: 'fld-msg', text: account.has_note ? 'This account has a note. It is read only when you open it.' : 'No note.' }),
            el('div', { class: 'kit-row' }, btn(account.has_note ? 'Show and edit the note' : 'Write a note', (ev) => editNote(account, editor, ev.currentTarget))),
            editor);
    }

    async function editNote(account, box, node) {
        const version = revealVersion;
        let text = '';
        if (account.has_note) {
            try {
                text = (await busy(node, () => api('POST', '/api/pm/value', { account: account.id, field: 'NOTE' }))).value;
            } catch (e) {
                if (e.code !== 'absent') { outcome('danger', message(e.code)); return; }
            }
        }
        if (version !== revealVersion || suspended || disposed || !box.isConnected) { return; }
        const note = textAreaField('Note', { rows: '6', maxlength: '16384' }, 'Only for you and the callers allowed to read values. Kept in Infisical too while Sync to Infisical is on.');
        note.input.value = text;
        text = null;
        const done = () => { note.input.value = ''; clear(box); refreshDetailAfterEditing(); };
        let needsText = false;
        const save = (clearIt) => async (ev) => {
            if (ev) { ev.preventDefault(); }
            if (!clearIt && needsText && !note.input.value) {
                outcome('warn', 'Enter the note again before saving, or choose Clear the note to remove it.');
                return;
            }
            let value = clearIt ? '' : note.input.value;
            const request = {
                action: 'note', account: account.id, note_b64: value ? utf8Base64(value) : null, expected_version: account.revision,
            };
            needsText = !clearIt && Boolean(value);
            value = null;
            note.input.value = '';
            const sent = write(request, request.note_b64 ? 'Note saved' : 'Note cleared', form);
            request.note_b64 = null;
            if (await sent) { done(); }
        };
        const form = el('form', { class: 'gate', onsubmit: save(false) }, note.box,
            el('div', { class: 'kit-row' },
                el('button', { type: 'submit', class: 'btn pri', text: 'Save the note' }),
                account.has_note ? btn('Clear the note', save(true), 'danger') : null,
                btn('Cancel', done, 'ghost')));
        clear(box).append(form);
        note.input.focus();
    }

    function clearNoteEditor() {
        const editor = main.querySelector('.pm-note-editor');
        if (!editor) { return; }
        const input = editor.querySelector('textarea');
        if (input) { input.value = ''; }
        clear(editor);
    }

    // ---------- Sync to Infisical ----------

    function syncSection(account) {
        const sync = account.sync || {};
        const on = Boolean(sync.marked);
        const last = lastSync.get(account.id) || sync.last;
        const result = el('div', { role: 'status' });
        if (last && last.outcome) { result.append(alertBox(syncTone(last.outcome), syncText(last), 'Last result')); }
        return detailSection('Sync to Infisical',
            el('p', { class: 'fld-msg', text: 'When on, the Default password, the note and the sign-in record (never the history) are kept in the password-manager project in Infisical. The TOTP seed is kept there only when its own switch is on.' }),
            el('div', { class: 'kit-row' },
                syncSwitchControl(account),
                syncStatusNode(account),
                on ? btn('Sync now', (ev) => busy(ev.currentTarget, () => runSync(account, 'now'))) : null),
            result);
    }

    async function runSync(account, action) {
        try {
            const doc = await api('POST', '/api/pm/sync', { account: account.id, action });
            lastSync.set(account.id, doc.result || {});
            announce('Sync: ' + syncText(doc.result));
        } catch (e) {
            lastSync.set(account.id, null);
            outcome('danger', message(e.code));
            return;
        }
        await load();
    }

    // ---------- TOTP seed (with typed-word gate matching passwords-*.png) ----------

    function totpSection(account) {
        const totp = account.totp || {};
        const reveals = el('div', { class: 'pm-reveal', hidden: true });
        return detailSection('TOTP seed',
            el('p', { class: 'fld-msg', text: totp.has_seed ? 'Stored' + (totp.auto ? '; OS enters the code automatically when it signs in.' : '.') : 'None.' }),
            el('div', { class: 'kit-row' },
                totp.has_seed ? btn('Copy seed', (ev) => copyValue(ev.currentTarget, { account: account.id, field: 'TOTP_SEED' })) : null,
                totp.has_seed ? btn('Reveal', () => reveal(account, null, reveals, 'TOTP_SEED'), 'ghost sm', { 'aria-label': 'Reveal the TOTP seed' }) : null,
                btn(totp.has_seed ? 'Change' : 'Set the seed', () => seedForm(account)),
                totp.has_seed ? btn('Remove…', () => removeSeedForm(account), 'danger') : null),
            seedSyncRow(account),
            reveals,
            el('div', { id: 'totp-form', class: 'pm-form' }));
    }

    function seedSyncRow(account) {
        const sync = account.sync || {};
        if (!sync.marked) { return null; }
        const on = Boolean(sync.seed);
        const toggle = el('button', {
            type: 'button', class: 'sw t-' + (on ? 'ok' : 'neutral'), role: 'switch', 'aria-checked': String(on),
            'aria-label': 'Sync the TOTP seed of ' + (account.label || account.path) + ' to Infisical',
        },
        el('span', { class: 't-sw-track', 'aria-hidden': 'true' }, el('span', { class: 't-sw-thumb' })),
        el('span', { class: 't-sw-st', text: on ? 'Seed in Infisical' : 'Seed on dev only' }));
        toggle.addEventListener('click', () => {
            if (staleDetailAction(toggle)) { return; }
            busy(toggle, () => runSync(account, on ? 'seed-off' : 'seed-on'));
        });
        return el('div', {}, el('div', { class: 'kit-row' }, toggle),
            el('p', { class: 'fld-msg', text: 'When on, whoever can read the project in Infisical has both the password and the code.' }));
    }

    function seedForm(account) {
        hideReveal();
        const box = formBox('totp');
        const first = textField('TOTP seed (base32, as the site shows it)', { type: 'password', autocomplete: 'off', required: true });
        const second = textField('Again', { type: 'password', autocomplete: 'off', required: true });
        const form = el('form', {
            class: 'gate',
            onsubmit: async (ev) => {
                ev.preventDefault();
                let a = first.input.value;
                let b = second.input.value;
                first.input.value = '';
                second.input.value = '';
                if (a !== b) { a = b = null; outcome('danger', 'The two entries differ; nothing was sent.'); return; }
                let encoded = utf8Base64(a);
                a = b = null;
                const request = withAck(form, {
                    action: 'set', account: account.id, field: 'TOTP_SEED', value_b64: encoded,
                    expected_version: (account.versions || {}).TOTP_SEED || 0,
                });
                encoded = null;
                const sent = write(request, 'TOTP seed saved', form);
                request.value_b64 = null;
                await sent;
            },
        }, el('h4', { class: 't-h', text: 'TOTP seed for ' + (account.label || account.path) }), first.box, second.box, ackBox(account),
        el('div', { class: 'kit-row' }, el('button', { type: 'submit', class: 'btn pri', text: 'Save' }), btn('Cancel', () => closeForm(), 'ghost')));
        box.append(form);
        first.input.focus();
    }

    function typedWordGate(title, introNodes, expectedWord, submitLabel, onConfirm, account) {
        const confirm = textField('Confirmation word', { name: 'confirm', placeholder: 'type the word', 'aria-label': 'Type the confirmation word', required: true });
        const submitBtn = el('button', { type: 'submit', class: 'btn danger', disabled: true, text: submitLabel });
        confirm.input.addEventListener('input', () => {
            submitBtn.disabled = confirm.input.value !== expectedWord;
        });
        const form = el('form', {
            class: 'panel-body gate',
            onsubmit: (ev) => {
                ev.preventDefault();
                if (confirm.input.value !== expectedWord) {
                    outcome('danger', 'Type ' + expectedWord + ' exactly to confirm.');
                    return;
                }
                onConfirm(form, confirm.input.value);
            },
        },
        el('div', { class: 'panel-hd' },
            el('span', { class: 'hd-l' }, kGlyph('danger'), el('span', { text: title })),
            el('span', { class: 'hd-r', text: 'typed-word gate' })),
        el('p', { class: 'kit-note' }, ...introNodes),
        confirm.box,
        account ? ackBox(account) : null,
        el('div', { class: 'dlg-acts' }, submitBtn, btn('Cancel', () => closeForm())));
        return form;
    }

    function removeSeedForm(account) {
        const box = formBox('totp');
        const form = typedWordGate(
            'Remove an entry',
            ['Removing TOTP seed for ', el('span', { class: 't-h', text: account.label || account.path }), ' cannot be undone. Type ', el('kbd', { text: 'TOTP_SEED' }), ' to unlock it.'],
            'TOTP_SEED',
            'Remove',
            (f) => write(withAck(f, {
                action: 'remove_field', account: account.id, field: 'TOTP_SEED', confirm: 'TOTP_SEED', expected_version: account.revision,
            }), 'TOTP seed removed', f),
            account);
        box.append(form);
    }

    // ---------- writes & conflict recovery ----------

    function outcome(tone, text) {
        const box = detailBox.querySelector('#outcome') || noticesBox;
        clear(box).append(alertBox(tone, text));
    }

    function formBox(name) {
        return clear(detailBox.querySelector('#' + name + '-form'));
    }

    function closeForm(refresh = true) {
        for (const box of main.querySelectorAll('.pm-form')) { clear(box); }
        if (refresh !== false) { refreshDetailAfterEditing(); }
    }

    function ackBox(account) {
        const ack = checkboxField('I checked the earlier unknown write; write again', false, { name: 'ack' });
        ack.box.hidden = !blocked(account);
        return ack.box;
    }

    function withAck(form, request) {
        if (form.elements.ack && form.elements.ack.checked) { request.acknowledge_unknown = true; }
        return request;
    }

    async function reloadDraft(form, accountId) {
        const loaded = await load();
        if (!detailBox.contains(form)) { return; }
        const fresh = loaded && byId(accountId);
        if (!fresh || !Number.isInteger(fresh.revision)) {
            outcome('danger', 'The current account could not be read. Your draft is kept; retry Reload and reapply.');
            offerDraftReload(form, accountId);
            return;
        }
        reviewedForms.set(form, fresh);
        const asDefault = form.elements.as_default;
        if (asDefault) {
            asDefault.disabled = !fresh.default;
            if (!fresh.default) { asDefault.checked = true; }
        }
        outcome('info', 'The account changed; it is now at revision ' + fresh.revision + '. Your draft is kept. '
            + 'Review the current details below, then submit the form again to apply at that revision. Nothing was saved '
            + 'by this reload. Re-enter any password, seed or note cleared on submit.');
        const out = detailBox.querySelector('#outcome');
        if (out) {
            out.append(el('dl', { class: 'col' },
                el('div', { class: 'data-row' }, el('dt', { class: 't-m', text: 'Current label' }), el('dd', { text: show(fresh.label) })),
                el('div', { class: 'data-row' }, el('dt', { class: 't-m', text: 'Current username' }), el('dd', { text: show(fresh.username) })),
                el('div', { class: 'data-row' }, el('dt', { class: 't-m', text: 'Current folder' }), el('dd', { text: show(fresh.path) })),
                el('div', { class: 'data-row' }, el('dt', { class: 't-m', text: 'Current origins' }), el('dd', { text: (fresh.origins || []).join(', ') }))));
        }
    }

    function offerDraftReload(form, accountId) {
        const out = detailBox.querySelector('#outcome');
        if (!out) { return; }
        const reload = btn('Reload and reapply', () => busy(reload, () => reloadDraft(form, accountId)), '', { 'data-draft-action': '' });
        out.append(reload);
    }

    async function write(request, done, form) {
        const reviewed = form && reviewedForms.get(form);
        if (reviewed && 'expected_version' in request) { request.expected_version = reviewed.revision; }
        const account = byId(request.account);
        const addingPassword = ['add_entry', 'restore'].includes(request.action)
            || (request.action === 'set' && request.field === 'PASSWORD');
        const capacity = addingPassword && account && (account.history || []).length >= MAX_HISTORY ? 'history' : 'store';
        let result;
        try {
            result = (await api('POST', '/api/pm/write', request)).result || {};
        } catch (e) {
            outcome('danger', message(e.code, capacity));
            const out = detailBox.querySelector('#outcome');
            if (e.code === 'conflict' && form && 'expected_version' in request && detailBox.contains(form) && out) {
                out.append(el('p', { class: 'fld-msg', text: 'Your draft is kept. Reload and reapply to review the current revision, then submit again; or copy the draft, Cancel and reopen the form.' }));
                offerDraftReload(form, request.account);
            }
            if (e.code === 'unresolved_unknown') {
                const ack = main.querySelector('.pm-form input[name="ack"]');
                if (ack) { ack.closest('label').hidden = false; }
            }
            return false;
        }
        if (form) { reviewedForms.delete(form); form.remove(); }
        await load();
        const failedSync = Boolean(result.sync && syncTone(result.sync.outcome) === 'danger');
        outcome(result.concurrent_change || failedSync ? 'warn' : 'ok', writeText(done, result));
        announce(done || 'Done');
        return true;
    }

    function recordFields(r) {
        const field = (label, name, value, attrs, help) => textField(label, Object.assign({ name, value: value || '' }, attrs || {}), help).box;
        const auth = selectField('Sign-in', AUTH.map((a) => [a, a]), r.auth || 'password');
        auth.input.name = 'auth';
        const idp = selectField('Signs in through (SSO)', [['', '(none)']].concat(accounts.filter((a) => a.id !== r.id)
            .map((a) => [a.id, a.label + ' — ' + a.path])), r.idp_account || '');
        idp.input.name = 'idp_account';
        const origins = textAreaField('Sites it fills on, one origin per line', { name: 'origins', rows: '3' },
            `https://HOST, or http:// for a private LAN host such as http://${C.deployment.lanExample} or http://nas.lan`);
        origins.input.value = (r.origins || []).join('\n');
        const totp = checkboxField('Enter the TOTP code automatically', Boolean(r.totp && r.totp.auto), { name: 'totp_auto' });
        return [
            field('Label', 'label', r.label, { required: true, maxlength: '200' }),
            field('Service (the shown name)', 'service', r.service, { maxlength: '200' }),
            field('Username', 'username', r.username, { maxlength: '320' }),
            field('Site (as written, may be any text)', 'site', r.site, { maxlength: '2000' }),
            origins.box,
            field('Login page (on one of the sites)', 'login_url', r.login_url, { type: 'url' }),
            auth.box, idp.box, totp.box,
        ];
    }

    function readRecord(form) {
        const f = form.elements;
        return {
            label: f.label.value.trim(), service: f.service.value.trim(), username: f.username.value, site: f.site.value,
            origins: f.origins.value.split('\n').map((s) => s.trim()).filter(Boolean), login_url: f.login_url.value.trim(),
            auth: f.auth.value, idp_account: f.idp_account.value, totp_auto: f.totp_auto.checked,
        };
    }

    function recordForm(account) {
        hideReveal();
        const box = formBox('account');
        const form = el('form', {
            class: 'gate',
            onsubmit: (ev) => {
                ev.preventDefault();
                const changes = changedFields(account, readRecord(form));
                if (!Object.keys(changes).length) { outcome('neutral', 'Nothing changed.'); return; }
                write(withAck(form, { action: 'meta', account: account.id, changes, expected_version: account.revision }), 'Saved', form);
            },
        }, el('h4', { class: 't-h', text: 'Edit ' + (account.label || account.path) }), ...recordFields(account), ackBox(account),
        el('div', { class: 'kit-row' }, el('button', { type: 'submit', class: 'btn pri', text: 'Save' }), btn('Cancel', () => closeForm(), 'ghost')));
        box.append(form);
    }

    function addForm() {
        hideReveal();
        selected = null;
        accountPath(SECTION_PATH.accounts);
        renderList();
        const box = clear(detailBox);
        const outBox = el('div', { id: 'outcome', role: 'status' });
        const formWrap = el('div', { id: 'account-form', class: 'pm-form' });
        const seg = (label, name) => textField(label, { name, required: true, pattern: '[a-z0-9][a-z0-9_\\-]{0,62}' }).box;
        const first = textField('First password (optional)', { type: 'password', autocomplete: 'new-password' });
        const second = textField('Again', { type: 'password', autocomplete: 'new-password' });
        const form = el('form', {
            class: 'gate',
            onsubmit: (ev) => {
                ev.preventDefault();
                const f = form.elements;
                const path = '/' + [f.category.value, f.folder_service.value, f.folder_account.value].join('/') + '/';
                const record = {};
                for (const [key, value] of Object.entries(readRecord(form))) {
                    if (value === '' || (key === 'totp_auto' && !value)) { continue; }
                    record[key] = value;
                }
                let a = first.input.value;
                let b = second.input.value;
                first.input.value = '';
                second.input.value = '';
                if (a !== b) { a = b = null; outcome('danger', 'The two passwords differ; nothing was sent.'); return; }
                const request = { action: 'add_account', account: path, record, ...(a ? { value_b64: utf8Base64(a) } : {}) };
                a = b = null;
                const sent = write(request, 'Account added', form);
                request.value_b64 = null;
                sent.then((ok) => {
                    if (!ok || disposed || suspended) { return; }
                    const added = accounts.find((x) => x.path === path);
                    if (added) { select(added, true); }
                });
            },
        },
        el('p', { class: 'fld-msg', text: 'The folder is /category/service/account/: lower-case letters, digits, - and _.' }),
        seg('Category (e.g. web, work)', 'category'),
        seg('Service folder (e.g. example-test)', 'folder_service'),
        seg('Account folder (e.g. user1)', 'folder_account'),
        ...recordFields({}), first.box, second.box,
        el('div', { class: 'kit-row' }, el('button', { type: 'submit', class: 'btn pri', text: 'Add' }), btn('Cancel', () => renderDetail(null), 'ghost')));
        formWrap.append(form);
        box.append(
            el('div', { class: 'panel-hd' }, el('h2', { id: 'detail-title', class: 'hd-l', text: 'Add an account' })),
            el('div', { class: 'panel-body' }, outBox, formWrap));
        detailBox.focus({ preventScroll: true });
    }

    function moveForm(account) {
        hideReveal();
        const box = formBox('account');
        const to = textField('New folder /category/service/account/', { name: 'to', required: true, value: account.path });
        const form = el('form', {
            class: 'gate',
            onsubmit: (ev) => {
                ev.preventDefault();
                write(withAck(form, { action: 'move_account', account: account.id, to: to.input.value.trim() }), 'Moved', form);
            },
        }, el('h4', { class: 't-h', text: 'Move to another folder' }), to.box, ackBox(account),
        el('div', { class: 'kit-row' }, el('button', { type: 'submit', class: 'btn pri', text: 'Move' }), btn('Cancel', () => closeForm(), 'ghost')));
        box.append(form);
    }

    function removeAccountForm(account) {
        hideReveal();
        const box = formBox('account');
        const form = typedWordGate(
            'Remove the account',
            ['Removing ', el('span', { class: 't-h', text: account.label || account.path }),
                ' moves it to Recently removed for 30 days' + (account.sync && account.sync.marked ? ' (unsynced first)' : '') + '. Type ',
                el('kbd', { text: account.path }), ' to unlock it.'],
            account.path,
            'Remove account',
            async (f, confirmVal) => {
                const ok = await write(withAck(f, {
                    action: 'remove_account', account: account.id, displayed_path: account.path, confirm: confirmVal,
                }), 'Account removed (restorable for 30 days' + (account.sync && account.sync.marked ? '; it was unsynced first' : '') + ')', f);
                if (ok && !disposed && !suspended) {
                    selected = null;
                    accountPath(SECTION_PATH.accounts);
                    renderList();
                    renderDetail(null);
                }
            },
            account);
        box.append(form);
    }

    // ---------- activity ----------

    async function loadActivity(account, box) {
        try {
            const doc = await api('POST', '/api/pm/audit', { account: account.id, limit: 20 });
            if (disposed) { return; }
            clear(box);
            const entries = Array.isArray(doc.entries) ? doc.entries : [];
            if (!entries.length) { box.append(el('p', { class: 'fld-msg', text: 'Nothing recorded yet.' })); return; }
            box.append(el('ul', { class: 'data-list' }, ...entries.map((e) => el('li', { class: 'data-row', text: auditLine(e) }))));
        } catch (e) {
            if (disposed) { return; }
            clear(box).append(alertBox('danger', message(e.code), 'The activity could not be read'));
        }
    }

    // ---------- bulk sync ----------

    function renderBulk() {
        bulkBar.hidden = chosen.size === 0;
        bulkCountNode.textContent = chosen.size + (chosen.size === 1 ? ' account selected' : ' accounts selected');
    }

    async function bulkSync(action) {
        const ids = Array.from(chosen);
        const box = clear(bulkResultsBox);
        const progress = el('span', { class: 'hd-r', text: 'Sync ' + action + ': 0 of ' + ids.length + '…' });
        const list = el('div', { class: 'data-list' });
        box.append(el('section', { class: 'panel', 'aria-label': 'Bulk sync results' },
            el('div', { class: 'panel-hd' },
                el('span', { class: 'hd-l', text: 'Sync ' + action + ' for ' + ids.length + (ids.length === 1 ? ' account' : ' accounts') }),
                progress),
            list));
        const buttons = [bulkOnBtn, bulkOffBtn, bulkNowBtn];
        for (const b of buttons) { b.disabled = true; }
        let done = 0;
        try {
            for (let i = 0; i < ids.length; i += BULK_BATCH) {
                const batch = ids.slice(i, i + BULK_BATCH);
                let results;
                try {
                    results = (await api('POST', '/api/pm/sync/bulk', { accounts: batch, action })).results || [];
                } catch (e) {
                    results = batch.map((account) => ({ account, ok: false, code: e.code }));
                }
                for (const r of results) {
                    const a = byId(r.account) || { label: r.account };
                    if (r.ok) { lastSync.set(r.account, r.result); }
                    list.append(el('div', { class: 'data-row' },
                        el('strong', { class: 't-h', text: a.label }),
                        r.ok ? kStatus(syncTone(r.result && r.result.outcome), syncText(r.result))
                            : kStatus('danger', message(r.code))));
                }
                done += batch.length;
                progress.textContent = 'Sync ' + action + ': ' + done + ' of ' + ids.length + (done < ids.length ? '…' : ' done.');
            }
            announce('Bulk sync done: ' + ids.length + ' results.');
        } finally {
            for (const b of buttons) { b.disabled = false; }
        }
        await load();
    }

    // ---------- CSV import ----------

    function pickCsv(file) {
        csvFile = file || null;
        if (!csvFile) { csvInput.value = ''; }
        preview = null;
        clear(importResultBox);
        csvStatus.textContent = csvFile ? csvFile.name + ' (' + csvFile.size + ' bytes)' : 'No file chosen';
    }

    async function sendCsv(mode) {
        let response;
        const headers = { 'X-OM-CSRF': csrf, 'Content-Type': 'text/csv', 'X-OM-Import': mode };
        if (mode === 'apply') { headers['X-OM-Preview-SHA256'] = preview.sha256; }
        try {
            response = await fetch('/api/pm/import', {
                method: 'POST', credentials: 'same-origin', cache: 'no-store', redirect: 'error', headers, body: csvFile,
            });
        } catch {
            return { ok: false, code: 'unreachable' };
        }
        if (response.status === 403) { return { ok: false, code: 'forbidden' }; }
        try { return await response.json(); } catch { return { ok: false, code: 'failed' }; }
    }

    const REMINDER = 'Delete the exported file from this device when you are done: it holds your passwords in plain text. OS did not create it and cannot remove it.';

    async function previewCsv(node) {
        const box = clear(importResultBox);
        if (!csvFile) { box.append(alertBox('warn', 'Choose a CSV file first.')); return; }
        if (csvFile.size > MAX_CSV) { box.append(alertBox('danger', message('too_large', 'import'))); return; }
        csvZone.setAttribute('aria-busy', 'true');
        const doc = await busy(node, () => sendCsv('preview'));
        csvZone.removeAttribute('aria-busy');
        if (!doc.ok) { box.append(alertBox('danger', message(doc.code, 'import'), 'Not previewed')); return; }
        const r = doc.result || {};
        preview = { sha256: r.csv_sha256 };
        const counts = r.counts || {};
        const dl = el('dl', { class: 'col' });
        for (const [key, label] of COUNTS) {
            if (counts[key] !== undefined) {
                dl.append(el('div', { class: 'data-row' }, el('dt', { class: 't-m', text: label }), el('dd', { text: show(counts[key]) })));
            }
        }
        const sites = counts.sites || {};
        const kinds = SITES.filter(([k]) => sites[k]).map(([k, label]) => sites[k] + ' ' + label);
        if (kinds.length) {
            dl.append(el('div', { class: 'data-row' }, el('dt', { class: 't-m', text: 'Sites' }), el('dd', { text: kinds.join(', ') })));
        }
        const refused = Array.isArray(r.refused) && r.refused.length
            ? el('div', { class: 'tbl-wrap t-scroll' }, el('table', { class: 'tbl' },
                el('caption', { text: 'Refused rows (by row number, never by content)' }),
                el('thead', {}, el('tr', {}, el('th', { scope: 'col', text: 'Row' }), el('th', { scope: 'col', text: 'Reason' }))),
                el('tbody', {}, ...r.refused.slice(0, 500).map((x) => el('tr', {},
                    el('td', { text: show(x.row) }), el('td', { text: String(x.reason || '').replace(/_/g, ' ') }))))))
            : null;
        const applyBtn = btn('Import these', () => applyCsv(applyBtn), 'pri');
        box.append(el('section', { class: 'panel', 'aria-label': 'Import preview' },
            el('div', { class: 'panel-hd' }, el('span', { class: 'hd-l', text: 'Preview: nothing has changed yet' })),
            el('div', { class: 'panel-body' },
                el('p', { class: 'fld-msg', text: r.reading === 'no_header' ? 'Read without a header row (4 or 5 fields per row).' : 'Read with its header row.' }),
                dl, refused,
                el('p', { class: 'fld-msg', text: 'Existing accounts only gain passwords and note text they lack: their Default, label, folder and sync never change. Nothing is synced to Infisical.' }),
                el('div', { class: 'kit-row' }, applyBtn, btn('Cancel', () => pickCsv(null), 'ghost')))),
        alertBox('info', REMINDER));
    }

    async function applyCsv(node) {
        if (!csvFile || !preview) { return; }
        const doc = await busy(node, () => sendCsv('apply'));
        if (!doc.ok) {
            importResultBox.append(alertBox('danger', message(doc.code, 'import'), 'Not imported'));
            return;
        }
        const r = doc.result || {};
        const counts = r.counts || {};
        clear(importResultBox).append(
            alertBox('ok', r.changed === false ? 'Nothing changed: everything in the file is already here.'
                : 'Imported: ' + show(counts.accounts_new) + ' new accounts, ' + show(counts.entries_new) + ' new passwords.', 'Imported'),
            alertBox('info', REMINDER));
        csvFile = null;
        preview = null;
        csvInput.value = '';
        csvStatus.textContent = 'No file chosen';
        await load();
    }

    // ---------- recently removed ----------

    async function loadRemoved() {
        const box = clear(removedListBox);
        box.append(loadingLine('Reading…'));
        let items = [];
        try {
            items = (await api('GET', '/api/pm/removed')).items || [];
        } catch (e) {
            clear(box).append(alertBox('danger', message(e.code)));
            return;
        }
        clear(box);
        if (!items.length) { box.append(el('p', { class: 'fld-msg', text: 'Nothing removed in the last 30 days.' })); return; }
        for (const item of items) {
            const a = item.account || {};
            const what = item.kind === 'account' ? 'Account ' + show(a.label) + ' (' + show(a.path) + ')'
                : 'A password of ' + show(a.label) + (item.entry ? ', from ' + (SOURCES[item.entry.source] || show(item.entry.source))
                    + ', added ' + when(item.entry.added_at) + (item.entry.was_default ? ' (it was the Default)' : '') : '');
            const restoreBtn = btn('Restore', null, '', { 'aria-label': 'Restore: ' + what });
            restoreBtn.addEventListener('click', () => busy(restoreBtn, async () => {
                if (await write({ action: 'restore', account: a.id, item: item.item }, 'Restored')) { await loadRemoved(); }
            }));
            box.append(el('div', { class: 'data-row' },
                el('div', {},
                    el('div', { class: 't-h', text: what }),
                    el('div', { class: 'fld-msg', text: 'removed ' + when(item.removed_at) + ' by ' + principalName((item.removed_by || {}).principal) + ' · restorable until ' + when(item.purge_after) })),
                restoreBtn));
        }
    }

    function toggleSection(section, opener, onOpen) {
        section.hidden = !section.hidden;
        opener.setAttribute('aria-expanded', String(!section.hidden));
        if (!section.hidden && onOpen) { onOpen(); }
    }

    // ---------- certificates (Tab 4 + per-account detail) ----------

    function digestView(sha256) {
        const full = el('code', { class: 't-h', hidden: true, text: show(sha256) });
        const toggle = btn('Show the full SHA-256', () => {
            full.hidden = !full.hidden;
            toggle.textContent = full.hidden ? 'Show the full SHA-256' : 'Hide it';
            toggle.setAttribute('aria-expanded', full.hidden ? 'false' : 'true');
        }, 'ghost sm', { 'aria-expanded': 'false' });
        const text = typeof sha256 === 'string' && sha256.length > 16 ? sha256.slice(0, 8) + '…' + sha256.slice(-8) : show(sha256);
        return el('div', { class: 'col' }, el('div', { class: 'kit-row' }, el('code', { text: 'SHA-256 ' + text }), toggle), full);
    }

    function renderCertExceptions(box, account, reload) {
        const items = Array.isArray(account && account.cert_exceptions) ? account.cert_exceptions : [];
        const out = el('div', { role: 'status' });
        if (!items.length) {
            box.append(emptyBox('No certificate exceptions',
                'A LAN device with a self-signed certificate can be accepted for its own private host only.'));
            return;
        }
        const hosts = [...new Set(items.map((i) => i && i.host).filter((h) => typeof h === 'string'))].sort();
        const list = el('div', { class: 'col' });
        for (const host of hosts) {
            const records = items.filter((i) => i && i.host === host);
            const revokeBtn = btn('Revoke', async () => {
                await busy(revokeBtn, async () => {
                    clear(out);
                    try {
                        const doc = await api('POST', '/api/pm/cert/revoke', { account: account.id, host });
                        const removed = (doc.result && doc.result.removed) || 0;
                        out.append(alertBox('ok', 'Revoked ' + removed + ' exception' + (removed === 1 ? '' : 's') + ' for '
                            + host + '. A tab still showing it closes at its next load.'));
                        if (reload) { await reload(); }
                        if (!out.isConnected) {
                            if (activeSection === 'certs') { certOutcomeBox.replaceChildren(out); }
                            else if (selected?.id === account.id) { detailBox.append(out); }
                        }
                    } catch (e) {
                        out.append(alertBox('danger', message(e.code)));
                    }
                });
            }, 'danger sm', { 'aria-label': 'Revoke the certificate exceptions for ' + host });
            const entries = records.map((r, i) => el('div', { class: 'data-row' },
                el('div', { class: 'kit-row' },
                    kBadge('neutral', account.partition || 'prod'),
                    kBadge(i === records.length - 1 ? 'ok' : 'neutral', i === records.length - 1 ? 'Latest' : 'Earlier'),
                    el('span', { class: 'fld-msg', text: [r.error ? show(r.error) : 'no error recorded', 'accepted by ' + certWho(r.accepted_by), when(r.accepted_at)].join(' · ') })),
                digestView(r.sha256)));
            list.append(el('div', { class: 'panel' },
                el('div', { class: 'panel-hd' },
                    el('span', { class: 'hd-l', text: host }),
                    el('span', { class: 'hd-r' }, el('span', { text: 'every port and scheme of this host' }), revokeBtn)),
                el('div', { class: 'data-list' }, ...entries)));
        }
        box.append(list, out);
    }

    async function loadCertTabs() {
        if (suspended || disposed) { return; }
        const seq = ++certTabsSeq;
        try {
            const doc = await api('GET', '/api/pm/cert/tabs');
            if (seq !== certTabsSeq || disposed) { return; }
            certTabsFresh = certTabsLoaded = true;
            clear(certTabsStatusBox);
            const tabs = doc.tabs || [];
            navCounts.certWarnings = tabs.length;
            renderTabs();
            clear(certTabsBox);
            for (const t of tabs) { certTabsBox.append(certWarningCard(t)); }
        } catch (e) {
            if (seq !== certTabsSeq || disposed) { return; }
            certTabsFresh = false;
            for (const node of certTabsBox.querySelectorAll('button, input, select, textarea')) { node.disabled = true; }
            clear(certTabsStatusBox).append(
                alertBox('danger', 'Certificate warnings could not be read. ' + message(e.code)
                    + (certTabsLoaded ? ' Earlier data is stale; its actions are disabled until a read succeeds.' : ' Retry to read them.')),
                btn('Retry', loadCertTabs));
        }
    }

    function certWarningCard(t) {
        const item = el('article', { class: 'panel' },
            el('div', { class: 'panel-hd' },
                el('span', { class: 'hd-l' },
                    kGlyph(t.private ? 'warn' : 'danger'),
                    el('span', { text: show(t.host) }),
                    t.private ? kBadge('warn', 'Warning now') : null,
                    kBadge(t.private ? 'warn' : 'danger', t.private ? 'Private host' : 'Public host')),
                el('span', { class: 'hd-r', text: show(t.error) })));
        const body = el('div', { class: 'panel-body' }, digestView(t.sha256));
        if (!t.private) {
            body.append(el('p', { class: 'fld-msg', text: 'A public site needs a valid certificate: OS never accepts an exception for it, and nobody can click through the warning.' }));
            item.append(body);
            return item;
        }
        if (t.accounts_unread) {
            body.append(alertBox('warn', 'The Password Manager could not be read (' + t.accounts_unread + ').'));
        }
        const matching = t.accounts || [];
        if (!matching.length) {
            body.append(el('p', { class: 'fld-msg', text: 'No account has an origin on ' + show(t.host) + '. Add the account on the Passwords page first, with an origin on this host, then accept its certificate.' }));
            item.append(body);
            return item;
        }
        const choice = selectField('Account', matching.map((a) => [a.id, show(a.label) + (a.username ? ' — ' + a.username : '') + ' (' + show(a.path) + ')']), matching[0].id);
        const acceptBtn = btn('Accept this certificate', async () => {
            if (!certTabsFresh) { return; }
            await busy(acceptBtn, async () => {
                clear(certOutcomeBox).append(loadingLine('Accepting and opening the page…'));
                try {
                    const doc = await api('POST', '/api/pm/cert/accept', { tab: t.tab, account: choice.input.value });
                    const r = doc.result || {};
                    const label = show(r.account && r.account.label);
                    const blockedMsg = WINDOW_MESSAGES[String(r.why || '').replace(/^window_/, '')];
                    clear(certOutcomeBox).append(alertBox(
                        r.proceeded ? 'ok' : 'warn',
                        r.proceeded
                            ? 'Accepted this certificate of ' + show(r.host) + ' for ' + label + '; the page is open.'
                            : blockedMsg || ('Accepted for ' + label + ', but the page did not open (' + show(r.why) + '). Reload the tab: OS opens it by itself while the exception exists.')));
                } catch (e) {
                    clear(certOutcomeBox).append(alertBox('danger', CERT_MESSAGES[e.code] || ('Not done (' + e.code + ').')));
                }
                await loadCertTabs();
                await loadCertificates();
            });
            if (!certTabsFresh) { acceptBtn.disabled = true; }
        }, 'pri', { 'aria-label': 'Accept this certificate of ' + show(t.host) });
        body.append(choice.box, el('div', { class: 'kit-row' }, acceptBtn));
        item.append(body);
        return item;
    }

    async function loadCertificates() {
        if (suspended || disposed) { return; }
        const seq = ++certificatesSeq;
        if (certAccountsList === null && !certsListBox.childNodes.length) {
            certsListBox.append(loadingLine('Reading certificate exceptions in both partitions…'));
        }
        try {
            const doc = await api('GET', '/api/pm/cert/list');
            if (seq !== certificatesSeq || disposed) { return; }
            const rows = Array.isArray(doc.accounts) ? doc.accounts : [];
            certAccountsList = rows;
            navCounts.certExceptions = rows.reduce((n, a) => n + (Array.isArray(a.cert_exceptions) ? a.cert_exceptions.length : 0), 0);
            renderTabs();
            clear(certsListBox);
            if (!rows.length) {
                certsListBox.append(emptyBox('No certificate exceptions', 'Neither partition holds an exception.'));
                return;
            }
            for (const a of rows) {
                const records = el('div', { class: 'col' });
                renderCertExceptions(records, a, loadCertificates);
                certsListBox.append(el('section', { class: 'panel' },
                    el('div', { class: 'panel-hd' },
                        el('span', { class: 'hd-l', text: a.label || a.path }),
                        el('span', { class: 'hd-r' }, kBadge('neutral', a.partition || 'prod'), el('span', { text: a.path }))),
                    el('div', { class: 'panel-body' }, records)));
            }
        } catch (e) {
            if (seq !== certificatesSeq || disposed) { return; }
            if (certAccountsList === null) {
                clear(certsListBox).append(alertBox('danger', message(e.code), 'Certificate exceptions could not be read'), btn('Retry', loadCertificates));
            }
        }
    }

    // ---------- live events & pending poll ----------

    async function pollPending(scheduled = false) {
        if (suspended || disposed || (globalThis.document && document.hidden)) { return; }
        if (!scheduled && Date.now() - pendingAt < PENDING_EVERY_MS) { return; }
        pendingAt = Date.now();
        try {
            const doc = await api('GET', '/api/pm/pending');
            if (disposed || suspended) { return; }
            const count = typeof doc.proposals === 'number' ? doc.proposals : 0;
            const before = lastPendingCount;
            lastPendingCount = count;
            if (before !== null) { await load(); }
        } catch { /* ignore transient poll failure */ }
    }

    function openEvents() {
        if (disposed || suspended || typeof WebSocket === 'undefined' || !globalThis.location || !location.host) { return; }
        clearTimeout(wsReconnectTimer);
        wsReconnectTimer = null;
        if (ws) { return; }
        let socket;
        try {
            socket = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/ws/events');
        } catch {
            return;
        }
        ws = socket;
        socket.addEventListener('open', () => {
            if (ws !== socket || disposed || suspended) { return; }
            wsDelay = 1000;
        });
        socket.addEventListener('message', (e) => {
            if (ws !== socket || disposed || suspended) { return; }
            let doc;
            try { doc = JSON.parse(e.data); } catch { return; }
            if (doc && Array.isArray(doc.waits)) { renderPageWaits(doc.waits); }
            else if (doc && doc.status && Array.isArray(doc.status.auth_waits)) { renderPageWaits(doc.status.auth_waits); }
            if (doc && (doc.type === 'offer' || doc.type === 'status')) { loadOffers(); }
            if (doc && (doc.type === 'certificate' || doc.type === 'engine' || doc.type === 'status')) { loadCertTabs(); }
            if (doc && doc.type === 'status') { pollPending(); }
        });
        socket.addEventListener('close', () => {
            if (ws !== socket) { return; }
            ws = null;
            if (disposed || suspended) { return; }
            clearTimeout(wsReconnectTimer);
            const delay = wsDelay;
            wsDelay = Math.min(wsDelay * 2, 15000);
            wsReconnectTimer = setTimeout(() => {
                wsReconnectTimer = null;
                openEvents();
            }, delay);
        });
    }

    function closeEvents() {
        clearTimeout(wsReconnectTimer);
        wsReconnectTimer = null;
        if (ws) {
            const socket = ws;
            ws = null;
            try { socket.close(); } catch { /* ignore */ }
        }
    }

    function refreshAll(opts) {
        return Promise.all([load(opts), loadWaits(), loadOffers(), loadCertTabs(), loadCertificates()])
            .then(([loaded]) => loaded);
    }

    // ---------- event listeners & lifecycle ----------

    searchInput.addEventListener('input', scheduleSearch);
    csvInput.addEventListener('change', () => pickCsv((csvInput.files || [])[0]));
    csvZone.addEventListener('dragover', (ev) => { ev.preventDefault(); csvZone.setAttribute('data-drop-target', ''); });
    csvZone.addEventListener('dragleave', () => csvZone.removeAttribute('data-drop-target'));
    csvZone.addEventListener('drop', (ev) => {
        ev.preventDefault();
        csvZone.removeAttribute('data-drop-target');
        pickCsv(((ev.dataTransfer && ev.dataTransfer.files) || [])[0]);
    });

    function restore() {
        if (disposed || main.isConnected === false) { return; }
        const wanted = wantedAccountId();
        const section = initialSection(props);
        if (section !== activeSection) { switchSection(section); }
        const account = wanted ? byId(wanted) : defaultVaultAccount();
        select(account, false);
    }

    function clearWaitInputs() {
        for (const inp of waitsListBox.querySelectorAll('input')) { inp.value = ''; }
    }

    function keepCodeVisible() {
        const viewport = window.visualViewport;
        const input = document.activeElement;
        if (!viewport) { return; }
        const focused = waitsListBox.contains(input) && input.matches('input.code6');
        const inset = focused ? Math.max(0, window.innerHeight - viewport.height - viewport.offsetTop) : 0;
        if (inset) { main.style.setProperty('--pw-viewport-inset', inset + 'px'); }
        else { main.style.removeProperty('--pw-viewport-inset'); }
        if (!focused) { return; }
        const form = input.form;
        const bounds = form.getBoundingClientRect();
        const top = viewport.offsetTop + 12;
        const bottom = viewport.offsetTop + viewport.height - 12;
        if (bounds.bottom > bottom) { window.scrollBy(0, bounds.bottom - bottom); }
        else if (bounds.top < top) { window.scrollBy(0, bounds.top - top); }
    }

    const onPopState = () => restore();
    const onPageHide = () => { hideReveal(); closeForm(false); clearWaitInputs(); clearNoteEditor(); clearCardValues(); pickCsv(null); };
    window.addEventListener('popstate', onPopState);
    window.visualViewport?.addEventListener('resize', keepCodeVisible);
    window.addEventListener('pagehide', onPageHide);

    const controller = {
        refresh: (opts) => refreshAll(opts),
        restore,
        resume() {
            if (disposed) { return Promise.resolve(); }
            suspended = false;
            wsDelay = 1000;
            openEvents();
            if (!pollTimer) { pollTimer = setInterval(() => pollPending(true), POLL_MS); }
            return refreshAll();
        },
        suspend() {
            suspended = true;
            loadSeq++;
            searchSeq++;
            offersSeq++;
            certTabsSeq++;
            certificatesSeq++;
            waitsSeq++;
            clearTimeout(searchTimer);
            clearInterval(pollTimer);
            pollTimer = null;
            dropReads();
            closeEvents();
            hideReveal();
            closeForm(false);
            clearWaitInputs();
            clearNoteEditor();
            clearCardValues();
            pickCsv(null);
            for (const id of [...cards.keys()]) { dropCard(id); }
        },
        setActive(enabled) {
            if (enabled) { controller.resume(); } else { controller.suspend(); }
        },
        dispose() {
            if (disposed) { return; }
            controller.suspend();
            disposed = true;
            window.removeEventListener('popstate', onPopState);
            window.visualViewport?.removeEventListener('resize', keepCodeVisible);
            window.removeEventListener('pagehide', onPageHide);
            tabButtons.clear();
            waitCards.clear();
            subBarHost.remove();
            main.remove();
        },
    };

    // Initial render & kick off
    switchSection(activeSection);
    renderDetail(null);
    openEvents();
    pollTimer = setInterval(() => pollPending(true), POLL_MS);
    controller.ready = refreshAll();
    pollPending();

    return controller;
}

const FILL_MESSAGES = {
    agent_in_control: 'Take control (or Stop agents) first: OS fills a login only while no agent can act.',
    control_changed: 'Control changed while filling. Nothing more was filled: tap Fill again.',
    document_changed: 'The tab changed page while filling. Nothing more was filled: tap Fill again.',
    tab_gone: 'That tab is gone.',
    unknown_tab: 'That tab is not open any more.',
    unknown_account: 'That account is not in the Password Manager any more.',
    origin_mismatch: 'No login field of this tab is on one of the account\'s sites.',
    no_login_form: 'The tab shows no login field.',
    no_password: 'The account has no saved password for this form.',
    certificate_pending: 'OS is still checking the certificate. Wait a moment, then Fill again.',
    certificate_unaccepted: 'Accept this certificate for the account first on the Passwords page. Nothing more was filled.',
    certificate_unknown: 'Load the login page again, then Fill. OS could not verify its certificate state.',
    get_form: 'This form sends its fields in the address, where the history would keep the password: OS does not fill it.',
    form_target: 'This form sends its fields into another window or frame, where OS could not keep the password from agents: OS does not fill it.',
    not_filled: 'The field did not take the whole value; OS emptied it. The tab stays kept from agents until it leaves the page.',
    unknown: 'The fill did not finish as expected. The tab stays kept from agents until it leaves the page: look at it before trying again.',
    malformed: 'The stored TOTP seed could not be used.',
    clock_unsynchronized: 'The system clock is not synchronized, so OS shows no TOTP code.',
};

function startEmbeddedQuickPanel(root) {
    const scope = root || document;
    const q$ = (id) => (scope && scope.querySelector ? scope.querySelector('#' + id) : null) || document.getElementById(id);
    const csrf = readCsrf();
    const PERIOD_MS = 30000;
    const nextPeriod = () => (Math.floor(Date.now() / PERIOD_MS) + 1) * PERIOD_MS;
    const codeProblem = (code) => FILL_MESSAGES[code] || message(code);

    let suspended = false;
    let disposed = false;
    let tree = null;
    let treeReading = false;
    let treeFailed = false;
    let accounts = [];
    let reading = null;
    let readAgain = null;
    let loadSeq = 0;

    const quick = {
        tab: null, typed: false, others: false, top: null,
        codes: new Map(), asking: new Set(), ticker: null,
        tabSeq: 0, codeSeq: 0, fillSeq: 0, open: false, ready: false, rows: new Map(),
    };

    async function api(method, path, body, signal) {
        const init = {
            method, credentials: 'same-origin', cache: 'no-store', redirect: 'error',
            headers: { 'X-OM-CSRF': csrf },
        };
        if (body !== undefined) {
            init.headers['Content-Type'] = 'application/json';
            init.body = JSON.stringify(body);
        }
        if (signal) { init.signal = signal; }
        let response;
        try { response = await fetch(path, init); } catch { throw new ApiError('unreachable', 0); }
        if (response.status === 403) { throw new ApiError('forbidden', 403); }
        let doc = null;
        try { doc = await response.json(); } catch { throw new ApiError('bad_answer', response.status); }
        if (!doc.ok) { throw new ApiError(doc.code || 'failed', response.status); }
        return doc;
    }

    const setText = (node, text) => { if (node && node.textContent !== text) { node.textContent = text; } };
    const setAttr = (node, name, value) => { if (node && node.getAttribute(name) !== value) { node.setAttribute(name, value); } };
    const totpNodes = () => {
        const box = q$('pw-quick');
        return box ? box.querySelectorAll('.panel-totp') : [];
    };

    function byId(id) { return accounts.find((a) => a.id === id) || null; }
    function idpName(a) {
        if (!a || !a.idp_account) { return ''; }
        const idp = byId(a.idp_account);
        return idp ? (idp.label || idp.path) : a.idp_account;
    }

    const isKitDrawer = () => Boolean(scope && scope.classList && scope.classList.contains('browser-drawer'));
    const legacyTone = (tone) => ({ ok: 'success', warn: 'warning', danger: 'danger' }[tone] || tone || 'neutral');

    function quickAlertNode(tone, text, live) {
        const kitDrawer = isKitDrawer();
        const role = live ? (tone === 'danger' ? 'alert' : 'status') : null;
        if (kitDrawer) {
            const t = validTone(tone);
            const cls = t === 'warn' ? 'alert warn' : 'alert';
            return el('p', { class: cls, 'data-tone': t, role, text });
        }
        return el('p', { class: 'alert ' + legacyTone(tone), role, text });
    }

    function quickStatus(tone, text, retry) {
        const box = q$('pw-status');
        if (!box) { return; }
        clear(box);
        const note = q$('pw-copy-note');
        if (note) { clear(note); }
        if (text) {
            const p = tone ? quickAlertNode(tone, text, true)
                : el('p', { class: isKitDrawer() ? 'fld-msg' : 'loading-indicator', role: 'status', text });
            box.append(p);
            if (retry) {
                box.append(el('button', {
                    type: 'button',
                    class: isKitDrawer() ? 'btn sm' : 'button secondary',
                    id: 'pw-retry',
                    text: 'Retry',
                    onclick: retry,
                }));
            }
        }
    }

    function quickCopyNote(tone, text) {
        const status = q$('pw-status');
        if (!status) { return; }
        let note = q$('pw-copy-note');
        if (!note && status.parentNode) {
            note = el('div', { id: 'pw-copy-note', class: isKitDrawer() ? '' : 'panel-status' });
            status.parentNode.insertBefore(note, status.nextSibling);
        }
        clear(status);
        if (note) {
            clear(note);
            if (text) { note.append(quickAlertNode(tone, text, false)); }
        }
    }

    async function quickCopy(node, source) {
        try {
            const done = await busy(node, () => copyFrom(node, source));
            if (done) { quickStatus('', ''); }
            else { quickCopyNote('warn', 'The browser refused the clipboard.'); }
        } catch (e) {
            quickCopyNote('danger', message(e.code));
        }
    }

    function drawCode(node) {
        const shown = quick.codes.get(node.getAttribute('data-account'));
        const left = shown && shown.code ? Math.ceil((shown.until - Date.now()) / 1000) : 0;
        const code = left > 0 ? shown.code.slice(0, 3) + ' ' + shown.code.slice(3) : '';
        const problem = !code && shown && shown.problem ? shown.problem : '';
        const codeEl = node.querySelector('.panel-code');
        setText(codeEl, code || (problem ? 'Code unavailable' : '··· ···'));
        node.toggleAttribute('data-problem', Boolean(problem));
        setAttr(node, 'aria-label', code ? 'Copy code ' + code
            : problem ? 'Code unavailable: ' + codeProblem(problem) + ' Tap to try again.' : 'Copy code, not read yet');
        if (isKitDrawer()) {
            setAttr(node, 'data-tip', problem ? codeProblem(problem) : 'Copy code');
            if (codeEl) { codeEl.removeAttribute('title'); }
        } else if (codeEl) {
            if (problem) { setAttr(codeEl, 'title', codeProblem(problem)); } else { codeEl.removeAttribute('title'); }
        }
        const fill = node.querySelector('.panel-fill');
        if (fill) { setAttr(fill, 'data-fill', String(Math.max(0, Math.min(30, left)))); }
    }

    function syncTicker() {
        const wanted = !disposed && quick.open && document.visibilityState !== 'hidden' && totpNodes().length > 0;
        if (wanted && !quick.ticker) { quick.ticker = setInterval(tick, 1000); }
        if (!wanted && quick.ticker) { clearInterval(quick.ticker); quick.ticker = null; }
    }

    function askCodes() {
        if (!quick.open || disposed) { syncTicker(); return; }
        const seq = quick.codeSeq;
        for (const node of totpNodes()) {
            const id = node.getAttribute('data-account');
            const shown = quick.codes.get(id);
            if (quick.asking.has(id) || (shown && (shown.code ? shown.until > Date.now() : Date.now() < shown.retryAt))) { continue; }
            quick.asking.add(id);
            api('POST', '/api/pm/code', { account: id }).then((doc) => {
                if (seq !== quick.codeSeq || disposed) { return; }
                const remaining = Number(doc.remaining);
                const ok = typeof doc.code === 'string' && /^\d{6,8}$/.test(doc.code) && remaining > 0;
                quick.codes.set(id, ok ? { code: doc.code, until: Date.now() + remaining * 1000 } : { problem: 'malformed', retryAt: nextPeriod() });
            }, (e) => {
                if (seq === quick.codeSeq && !disposed) { quick.codes.set(id, { problem: e.code, retryAt: nextPeriod() }); }
            }).finally(() => {
                if (seq !== quick.codeSeq || disposed) { return; }
                quick.asking.delete(id);
                for (const n of totpNodes()) { drawCode(n); }
            });
        }
        syncTicker();
    }

    function tick() {
        for (const node of totpNodes()) { drawCode(node); }
        askCodes();
    }

    async function copyCode(a, node) {
        const seq = quick.codeSeq;
        const current = () => quick.open && seq === quick.codeSeq && !disposed;
        const shown = quick.codes.get(a.id);
        const fresh = shown && shown.code && shown.until - Date.now() > 1000;
        const source = fresh ? shown.code : api('POST', '/api/pm/code', { account: a.id }).then((doc) => {
            if (current()) { quick.codes.set(a.id, { code: doc.code, until: Date.now() + Number(doc.remaining) * 1000 }); }
            return doc.code;
        });
        try {
            const done = await busy(node, () => copyFrom(node, source));
            if (!current()) { return; }
            drawCode(node);
            if (done) { quickStatus('', ''); }
            else { quickCopyNote('warn', 'The browser refused the clipboard. The code is shown on the button.'); }
        } catch (e) {
            if (current()) { quickCopyNote('danger', codeProblem(e.code)); }
        }
    }

    function totpButton(a) {
        const kitDrawer = isKitDrawer();
        const node = kitDrawer
            ? el('button', { type: 'button', class: 'btn sm panel-totp copy-button', 'data-account': a.id, 'data-tip': 'Copy code' },
                el('span', { class: 'panel-totp-head' },
                    el('span', { class: 'panel-code t-h', 'aria-hidden': 'true' }),
                    globalThis.CESite && globalThis.CEUI ? window.CESite.nodes(window.CEUI.ic('copy', 'ic-xs')) : null),
                el('span', { class: 'panel-track', 'aria-hidden': 'true' },
                    el('span', { class: 'panel-fill', 'data-fill': '0' })))
            : el('button', { type: 'button', class: 'button secondary panel-totp copy-button', 'data-account': a.id, title: 'Copy' },
                copyGlyph(),
                el('span', { class: 'panel-code text-prose', 'aria-hidden': 'true' }),
                el('span', { class: 'toolbar-separator panel-track' },
                    el('span', { class: 'badge warning panel-fill', 'data-fill': '0' })));
        node.addEventListener('click', () => copyCode(a, node));
        drawCode(node);
        return node;
    }

    async function quickFill(a, node) {
        if (!quick.open || disposed) { return; }
        if (!quick.ready) { quickStatus('', 'Reading the tab…'); return; }
        const tab = quick.tab;
        const name = a.label || a.path;
        if (!tab) { quickStatus('warn', 'No web page is open in this browser.'); return; }
        const seq = ++quick.fillSeq;
        quickStatus('', 'Filling ' + name + '…');
        try {
            const doc = await busy(node, async () => {
                const looked = await api('POST', '/api/fill/accounts', { tab: tab.tab });
                if (!(looked.accounts || []).some((x) => x.account_id === a.id)) {
                    throw new ApiError((looked.login_origins || []).length ? 'origin_mismatch' : 'no_login_form');
                }
                return api('POST', '/api/fill', { tab: looked.tab, account_id: a.id, epoch: looked.epoch, document: looked.document });
            });
            if (seq !== quick.fillSeq || !quick.open || disposed) { return; }
            const filled = (doc.result && doc.result.filled) || [];
            quickStatus('ok', 'Filled the ' + (filled.join(' and ') || 'login') + ' of ' + name + '. Submit the form yourself.');
        } catch (e) {
            if (seq !== quick.fillSeq || !quick.open || disposed) { return; }
            quickStatus('danger', FILL_MESSAGES[e.code] || message(e.code));
        }
    }

    const rowSignature = (a, isBest) => JSON.stringify([a.label, a.path, a.username, a.idp_account, a.default, a.default_confirmed,
        Boolean(a.totp && a.totp.has_seed), isProtectedAccount(a), Boolean(isBest)]);

    function quickRow(a, isBest) {
        const name = a.label || a.path;
        const prot = isProtectedAccount(a);
        const isDefault = Boolean(a.default) && a.default_confirmed !== false;
        const idp = !a.username ? idpName(a) : '';
        const subText = a.username ? a.username : idp ? 'signs in through ' + idp : '—';
        const kitDrawer = isKitDrawer();
        const provider = typeof a.label === 'string' && a.label.startsWith('github.com') ? 'github' : 'key';
        const userDisabled = prot || !a.username;
        const passDisabled = prot || !a.default;
        const userTip = prot ? 'Protected: no copy'
            : idp ? 'No username: signs in through ' + idp
                : a.username ? 'Copy username' : 'No username';
        const passTip = prot ? 'Protected: no copy' : passDisabled ? 'No saved password' : 'Copy password';
        const userLabel = prot ? 'Copy the username of ' + name + ': protected provider key, no copy'
            : idp ? 'Copy the username of ' + name + ': none, it signs in through ' + idp
                : 'Copy the username of ' + name;
        const passLabel = prot ? 'Copy the Default password of ' + name + ': protected provider key, no copy'
            : 'Copy the Default password of ' + name;
        const copyUser = kitDrawer
            ? el('button', {
                type: 'button', class: 'btn sm panel-icon-button copy-button', disabled: userDisabled,
                'data-tip': userTip, 'aria-label': userLabel,
                onclick: (ev) => quickCopy(ev.currentTarget, a.username),
            }, globalThis.CESite && globalThis.CEUI ? window.CESite.nodes(window.CEUI.ic('copy', 'ic-xs')) : null, el('span', { text: 'User' }))
            : el('button', {
                type: 'button', class: 'button secondary copy-button panel-icon-button', disabled: userDisabled,
                title: userTip, 'aria-label': userLabel,
                onclick: (ev) => quickCopy(ev.currentTarget, a.username),
            }, copyGlyph(), svgIcon('pm-icon-copy-user', 'button-icon pm-copy-ic', '0 0 20 20'));
        const copyPass = kitDrawer
            ? el('button', {
                type: 'button', class: 'btn sm panel-icon-button copy-button', disabled: passDisabled,
                'data-tip': passTip, 'aria-label': passLabel,
                onclick: (ev) => quickCopy(ev.currentTarget, api('POST', '/api/pm/value', { account: a.id, field: 'PASSWORD' }).then((d) => d.value)),
            }, globalThis.CESite && globalThis.CEUI ? window.CESite.nodes(window.CEUI.ic('key', 'ic-xs')) : null, el('span', { text: 'Pass' }))
            : el('button', {
                type: 'button', class: 'button secondary copy-button panel-icon-button', disabled: passDisabled,
                title: passTip, 'aria-label': passLabel,
                onclick: (ev) => quickCopy(ev.currentTarget, api('POST', '/api/pm/value', { account: a.id, field: 'PASSWORD' }).then((d) => d.value)),
            }, copyGlyph(), svgIcon('pm-icon-copy-pass', 'button-icon pm-copy-ic', '0 0 20 20'));
        const fillClass = kitDrawer
            ? 'btn sm' + (isBest ? ' pri' : '') + ' panel-fill-button'
            : (isBest ? 'button panel-fill-button' : 'button secondary panel-fill-button');
        const rowIcon = globalThis.CESite && globalThis.CEUI
            ? window.CESite.nodes(provider === 'github'
                ? '<svg class="brand-ic" data-identity="github" viewBox="0 0 16 16" aria-hidden="true"><use href="#ic-github"/></svg>'
                : window.CEUI.ic('key', 'ic-xs'))
            : null;
        const row = kitDrawer
            ? el('li', { class: 'panel-row data-row', 'aria-current': isBest ? 'true' : null },
                el('span', { class: 'panel-who' },
                    el('span', { class: 'kind-inline' },
                        rowIcon,
                        el('strong', { class: 't-h', text: name })),
                    el('span', { class: 'panel-sub t-m' }, el('span', { class: 'panel-user', text: subText }),
                        isDefault ? el('span', { class: 'badge p-info panel-default', text: 'Default' }) : null)),
                el('span', { class: 'panel-acts', role: 'group', 'aria-label': name },
                    a.totp && a.totp.has_seed ? totpButton(a) : null,
                    copyUser,
                    copyPass,
                    el('button', {
                        type: 'button', class: fillClass,
                        text: 'Fill', 'aria-label': 'Fill ' + name + ' into the tab',
                        onclick: (ev) => quickFill(a, ev.currentTarget),
                    })))
            : el('li', { class: 'panel-row', 'aria-current': isBest ? 'true' : null },
                svgIcon('panel-icon-key', 'button-icon panel-row-ic'),
                el('span', { class: 'panel-who' },
                    el('strong', { class: 'text-prose', text: name }),
                    el('span', { class: 'panel-sub text-muted' }, el('span', { class: 'panel-user', text: subText }),
                        isDefault ? el('span', { class: 'badge outline info panel-default', text: 'Default' }) : null)),
                el('span', { class: 'panel-acts', role: 'group', 'aria-label': name },
                    a.totp && a.totp.has_seed ? totpButton(a) : null,
                    copyUser,
                    copyPass,
                    el('button', {
                        type: 'button', class: fillClass,
                        text: 'Fill', 'aria-label': 'Fill ' + name + ' into the tab',
                        onclick: (ev) => quickFill(a, ev.currentTarget),
                    })));
        row.ceSignature = rowSignature(a, isBest);
        return row;
    }

    function kept(used, key, make) {
        let node = quick.rows.get(key);
        if (!node) { node = make(); quick.rows.set(key, node); }
        used.add(key);
        return node;
    }

    function accountRow(used, a, isBest) {
        const key = 'a:' + a.id;
        const before = quick.rows.get(key);
        if (before && before.ceSignature !== rowSignature(a, isBest)) { quick.rows.delete(key); }
        return kept(used, key, () => quickRow(a, isBest));
    }

    function drawContext() {
        const ctx = q$('pw-context');
        if (!ctx) { return; }
        clear(ctx);
        const host = quick.tab ? hostOf(quick.tab.origin) : '';
        if (host) {
            ctx.append(el('span', { text: 'This tab' }), ' ', el('strong', { class: isKitDrawer() ? 't-h' : 'text-prose', text: host }));
            ctx.hidden = false;
        } else {
            ctx.hidden = true;
        }
    }

    function drawHint() {
        const hint = q$('pw-hint');
        if (hint) {
            setText(hint, 'Enter fills the top match · Esc closes' + (quick.tab ? ' · filtered from ' + hostOf(quick.tab.origin) : ''));
        }
    }

    function renderQuick() {
        const box = q$('pw-quick');
        if (!box || !quick.open || disposed) { return; }
        const kitDrawer = isKitDrawer();
        const qInput = q$('pw-q');
        const query = qInput ? qInput.value : '';
        const ranked = rankAccounts(accounts, query, quick.tab ? quick.tab.origin : null);
        const matches = q$('pw-match-count');
        if (matches) {
            const count = ranked.groups.find(group => group.key === 'site')?.accounts.length ?? 0;
            matches.textContent = count + (count === 1 ? ' sign-in matches this page' : ' sign-ins match this page');
            matches.hidden = count === 0;
        }
        const used = new Set();
        const nodesList = [];
        quick.top = null;
        for (const g of ranked.groups) {
            if (!g.accounts.length) { continue; }
            quick.top = quick.top || g.accounts[0];
            const sec = kept(used, 'g:' + g.key, () => el('div', { class: 'panel-sec' },
                el('h3', { class: kitDrawer ? 'panel-group t-m' : 'panel-group text-muted' }),
                el('span', { class: kitDrawer ? 'fld-msg' : 'text-muted small', text: 'copy or fill' })));
            setText(sec.querySelector('.panel-group'), g.title);
            const ul = kept(used, 'ul:' + g.key, () => el('ul', { class: 'panel-logins', 'aria-label': g.title }));
            setAttr(ul, 'aria-label', g.title);
            const items = [];
            for (const a of g.accounts.slice(0, LISTED)) { items.push(accountRow(used, a, a.id === quick.top.id)); }
            placeNodes(ul, items);
            nodesList.push(sec, ul);
        }
        if (!tree && treeReading) {
            nodesList.push(kept(used, 'loading', () => el('p', { class: kitDrawer ? 'fld-msg' : 'loading-indicator', role: 'status', 'aria-busy': 'true', text: 'Reading the accounts…' })));
        }
        if (!quick.top && tree) {
            const empty = kept(used, 'empty', () => el('p', { class: kitDrawer ? 'panel-empty t-m' : 'panel-empty text-muted' }));
            setText(empty, accounts.length ? 'No account mentions ' + query.trim() + '.' : 'No accounts yet.');
            nodesList.push(empty);
        }
        if (ranked.others.length) {
            const more = kept(used, 'more', () => el('button', {
                type: 'button', class: kitDrawer ? 'btn ghost panel-more' : 'button secondary panel-more',
                onclick: () => { quick.others = !quick.others; renderQuick(); },
            }));
            setText(more, 'Other accounts · ' + ranked.others.length + (quick.others ? ' ▾' : ' ▸'));
            setAttr(more, 'aria-expanded', String(quick.others));
            nodesList.push(more);
            if (quick.others) {
                const ul = kept(used, 'ul:others', () => el('ul', { class: 'panel-logins', 'aria-label': 'Other accounts' }));
                const items = [];
                for (const a of ranked.others.slice(0, LISTED)) { items.push(accountRow(used, a, false)); }
                placeNodes(ul, items);
                nodesList.push(ul);
            }
        }
        for (const key of [...quick.rows.keys()]) { if (!used.has(key)) { quick.rows.delete(key); } }
        placeNodes(box, nodesList);
        askCodes();
        drawContext();
        drawHint();
    }

    function load(options) {
        if (suspended || disposed) { return Promise.resolve(undefined); }
        const replace = Boolean(options && options.replace) && reading !== null
            && Date.now() - reading.since >= TREE_LIMIT_MS;
        if (reading && !replace) {
            if (!readAgain) {
                let resolve;
                const promise = new Promise((r) => { resolve = r; });
                readAgain = { promise, resolve };
            }
            return readAgain.promise;
        }
        if (replace) { reading.abort.abort(); }
        const read = { since: Date.now(), abort: new AbortController() };
        const timer = setTimeout(() => read.abort.abort('timeout'), TREE_LIMIT_MS);
        read.done = readTree(read.abort.signal).then((v) => v, () => undefined);
        reading = read;
        read.done.then(() => {
            clearTimeout(timer);
            if (reading !== read) { return; }
            reading = null;
            const waiting = readAgain;
            readAgain = null;
            if (waiting) { waiting.resolve(load()); }
        });
        if (replace && readAgain) {
            const waiting = readAgain;
            readAgain = null;
            waiting.resolve(read.done);
        }
        return read.done;
    }

    function dropReads() {
        if (reading) { reading.abort.abort(); }
        reading = null;
        const waiting = readAgain;
        readAgain = null;
        if (waiting) { waiting.resolve(undefined); }
    }

    async function readTree(signal) {
        if (suspended || disposed) { return; }
        const seq = ++loadSeq;
        treeReading = true;
        renderQuick();
        try {
            const doc = await api('GET', '/api/pm/tree', undefined, signal);
            if (seq !== loadSeq || disposed) { return; }
            treeReading = false;
            if (treeFailed) { treeFailed = false; quickStatus('', ''); }
            tree = doc.tree || {};
            accounts = Array.isArray(tree.accounts) ? tree.accounts : [];
        } catch (e) {
            if (seq !== loadSeq || disposed) { return; }
            treeReading = false;
            tree = null;
            accounts = [];
            const why = signal?.aborted && signal.reason === 'timeout'
                ? 'The Password Manager did not answer within ' + TREE_LIMIT_MS / 1000 + ' seconds. Refresh to try again.'
                : message(e.code);
            quickStatus('danger', 'The Password Manager could not be read. ' + why, () => load({ replace: true }));
            treeFailed = true;
            renderQuick();
            return;
        }
        renderQuick();
        return true;
    }

    async function quickOpen() {
        quick.open = true;
        quick.ready = false;
        quick.typed = false;
        quick.others = false;
        quickStatus('', '');
        const input = q$('pw-q');
        if (input && globalThis.matchMedia && matchMedia('(min-width: 961px) and (pointer: fine)').matches) {
            input.focus({ preventScroll: true });
        }
        const seq = ++quick.tabSeq;
        let tabs = [];
        try { tabs = (await api('GET', '/api/fill/tabs')).tabs || []; } catch { tabs = []; }
        if (seq !== quick.tabSeq || !quick.open || suspended || disposed) { return; }
        quick.tab = pickTab(tabs);
        quick.ready = true;
        if (input && !quick.typed) { input.value = quick.tab ? siteName(hostOf(quick.tab.origin)).word : ''; }
        renderQuick();
    }

    function quickClose() {
        quick.open = false;
        quick.ready = false;
        quick.tabSeq++;
        quick.codeSeq++;
        quick.fillSeq++;
        quick.codes.clear();
        quick.asking.clear();
        quick.tab = null;
        quick.top = null;
        quick.typed = false;
        quick.others = false;
        syncTicker();
        quick.rows.clear();
        const box = q$('pw-quick');
        if (box) { clear(box); }
        const input = q$('pw-q');
        if (input) { input.value = ''; }
        drawContext();
        drawHint();
        quickStatus('', '');
    }

    const input = q$('pw-q');
    const clearBtn = q$('pw-q-clear');
    const onInput = () => { quick.typed = true; quick.others = false; renderQuick(); };
    const onKeyDown = (ev) => {
        if (ev.key === 'Enter' && !ev.isComposing) {
            ev.preventDefault();
            if (!quick.ready || !quick.top) { return; }
            const row = quick.rows.get('a:' + quick.top.id);
            if (row) { quickFill(quick.top, row.querySelector('.panel-fill-button')); }
        }
    };
    const onClear = () => { if (input) { input.value = ''; quick.typed = true; renderQuick(); input.focus(); } };
    const onVis = () => { if (document.visibilityState === 'hidden') { syncTicker(); } else if (quick.open) { tick(); } };
    if (input) {
        input.addEventListener('input', onInput);
        input.addEventListener('keydown', onKeyDown);
    }
    if (clearBtn) { clearBtn.addEventListener('click', onClear); }
    if (globalThis.document && typeof document.addEventListener === 'function') {
        document.addEventListener('visibilitychange', onVis);
    }

    return {
        refresh: (opts) => load(opts),
        restore() {},
        resume() {
            if (disposed) { return Promise.resolve(); }
            suspended = false;
            if (input) { quickOpen(); }
            return load();
        },
        suspend() {
            suspended = true;
            loadSeq++;
            dropReads();
            if (input) { quickClose(); }
        },
        dispose() {
            if (disposed) { return; }
            disposed = true;
            suspended = true;
            loadSeq++;
            dropReads();
            if (input) {
                quickClose();
                input.removeEventListener('input', onInput);
                input.removeEventListener('keydown', onKeyDown);
            }
            if (clearBtn) { clearBtn.removeEventListener('click', onClear); }
            if (globalThis.document && typeof document.removeEventListener === 'function') {
                document.removeEventListener('visibilitychange', onVis);
            }
        },
    };
}

export async function startPasswords(root, options = {}) {
    const scope = root || document;
    if (options && options.embedded) {
        return startEmbeddedQuickPanel(scope);
    }
    const selector = '[data-om-mount="passwords"]';
    const placeholder = scope.matches?.(selector) ? scope : scope.querySelector(selector);
    const target = placeholder || scope;
    let props = {};
    if (placeholder && placeholder.dataset && placeholder.dataset.omProps) {
        try { props = JSON.parse(placeholder.dataset.omProps); } catch { props = {}; }
    }
    return mountPasswords(target, props);
}

if (globalThis.CESite) {
    window.CESite.mount('passwords', target => startPasswords(target).then(controller => controller.ready));
}
