// The Files adapter (#530, #785, #787): Downloads and read-only redacted Evidence in the template and viewer drawer.
import { api, banner, bytes, copyFrom, copyGlyph, csrf, el } from './common.js';

const RUNNING = ['in_progress', 'uploading'];
const STATES = { in_progress: 'downloading', uploading: 'uploading', partial: 'partial' };
const EVIDENCE_ID = /^[0-9a-f]{32}$/;
const EVIDENCE_KINDS = new Set(['evidence', 'report']);
const EVIDENCE_PATH = '/files/evidence';
const EVIDENCE_DEFAULT_LIMIT = 400;
const EVIDENCE_MAX_LIMIT = 2000;
const FILES_EVIDENCE_PREFIX = '/files/evidence/';
const BAD_PERCENT = /%(?![0-9A-Fa-f]{2})/;
const EVIDENCE_SEG_BAD = /[/\\\x00-\x1f\x7f-\x9f]/;
const LONE_SURROGATE = /(?:^|[^\uD800-\uDBFF])[\uDC00-\uDFFF]|[\uD800-\uDBFF](?![\uDC00-\uDFFF])/;
const utf8 = new TextEncoder();

export function parseEvidenceDeepLink(pathname) {
    if (typeof pathname !== 'string' || !pathname.startsWith(FILES_EVIDENCE_PREFIX) || pathname.length > 2048) {
        return null;
    }
    const rest = pathname.slice(FILES_EVIDENCE_PREFIX.length);
    if (!rest) { return null; }
    const decoded = [];
    for (const seg of rest.split('/')) {
        if (!seg || BAD_PERCENT.test(seg)) { return null; }
        let part;
        try {
            part = decodeURIComponent(seg);
        } catch {
            return null;
        }
        if (!part || part === '.' || part === '..'
            || EVIDENCE_SEG_BAD.test(part) || LONE_SURROGATE.test(part)
            || utf8.encode(part).length > 255) {
            return null;
        }
        decoded.push(part);
    }
    return {
        relPath: decoded.join('/'),
    };
}

async function markEvidencePostRead(proof, scope) {
    if (!evidenceHandle(proof)) { return false; }
    for (let attempt = 0; attempt < 2; attempt += 1) {
        try {
            const res = await api('POST', '/api/evidence/read', { proof }, undefined, scope);
            if (res && res.ok === true) {
                if (typeof window !== 'undefined' && typeof window.dispatchEvent === 'function' && typeof CustomEvent === 'function') {
                    window.dispatchEvent(new CustomEvent('om-evidence-post-read'));
                }
                return true;
            }
            return false;
        } catch (err) {
            const retryable = !err || err.code === 'network' || err.code === 'unavailable' || err.status >= 500;
            if (!retryable || attempt === 1) { return false; }
        }
    }
    return false;
}
const TAIL = 12;
const CUT_FROM = 16;
const DAY_MS = 86400000;
const PREVIEW_ROWS = 4;
const downloads = new WeakMap();

export function splitName(name) {
    const text = String(name || '');
    return text.length > CUT_FROM ? [text.slice(0, -TAIL), text.slice(-TAIL)] : [text, ''];
}

export function fileSize(n) {
    if (typeof n !== 'number' || !isFinite(n) || n < 0) { return '—'; }
    if (n < 1000) { return n + ' B'; }
    if (n < 1e6) { return Math.round(n / 1000) + ' KB'; }
    if (n < 1e9) { return (n / 1e6).toFixed(1) + ' MB'; }
    return (n / 1e9).toFixed(1) + ' GB';
}

const parts = (d, options) => Object.fromEntries(new Intl.DateTimeFormat('en-US', { ...options, timeZone: 'Asia/Shanghai' })
    .formatToParts(d).map((p) => [p.type, p.value]));

// China time, short: "19:02" today, "Thu 16:05" within the last six days, "Nov 17" before, "Nov 17, 2025" another year.
export function shortTime(value, now) {
    const d = new Date(typeof value === 'number' ? value : String(value || ''));
    if (value === null || value === undefined || value === '' || isNaN(d.getTime())) { return '—'; }
    const ref = new Date(now === undefined ? Date.now() : now);
    const day = (x) => { const p = parts(x, { year: 'numeric', month: '2-digit', day: '2-digit' }); return Date.UTC(+p.year, +p.month - 1, +p.day); };
    const days = Math.round((day(ref) - day(d)) / DAY_MS);
    const t = parts(d, { hour: '2-digit', minute: '2-digit', hourCycle: 'h23', weekday: 'short', month: 'short', day: 'numeric', year: 'numeric' });
    const clock = t.hour + ':' + t.minute;
    if (days === 0) { return clock; }
    if (days > 0 && days <= 6) { return t.weekday + ' ' + clock; }
    return t.month + ' ' + t.day + (parts(ref, { year: 'numeric' }).year === t.year ? '' : ', ' + t.year);
}

function finishedAt(d) {
    const at = typeof d?.completed_at === 'string' ? Date.parse(d.completed_at) : NaN;
    return isNaN(at) ? null : at;
}

export function newestFirst(rows) {
    const running = d => RUNNING.includes(d?.state);
    return (Array.isArray(rows) ? rows : []).slice().sort((a, b) => (running(b) - running(a))
        || ((finishedAt(b) ?? -Infinity) - (finishedAt(a) ?? -Infinity)));
}

function filename(row) {
    const name = row?.name;
    if (typeof name !== 'string' || !name || utf8.encode(name).length > 255 || /[/\\\p{Cc}]/u.test(name)
        || name === '.' || name === '..') { return null; }
    return name;
}

function evidenceHandle(value) {
    return typeof value === 'string' && EVIDENCE_ID.test(value) ? value : '';
}

function boundedText(value, max = 4096) {
    return typeof value === 'string' ? value.slice(0, max) : '';
}

// Builds the nested Evidence tree using opaque server folder IDs (preventing redacted-label collisions),
// truthful per-folder totals under partial listings, and newest-descendant interleaving of direct files and branches.
export function buildEvidenceTree(files, groups, folders, { showRepositoryRoots = false } = {}) {
    const root = { type: 'folder', id: '', key: '[]', name: '', folders: new Map(), files: [], children: [], shown: 0, total: null, recency: Infinity, seq: 0 };
    const folderMeta = folders && typeof folders === 'object' ? folders : null;
    const groupTotalsById = new Map();
    const groupTotalsByKey = new Map();
    let evidenceGroupTotal = 0;
    let hasEvidenceGroup = false;
    for (const g of Array.isArray(groups) ? groups : []) {
        const gParts = Array.isArray(g?.parts) && g.parts.length ? g.parts.map(p => boundedText(String(p), 512))
            : typeof g?.name === 'string' && g.name ? boundedText(g.name, 4096).split('/') : [];
        if (!gParts.length) { continue; }
        const total = typeof g.total === 'number' && isFinite(g.total) && g.total >= 0 ? g.total : 0;
        const gid = evidenceHandle(g.id);
        if (gid) {
            groupTotalsById.set(gid, total);
        }
        const key = JSON.stringify(gParts);
        groupTotalsByKey.set(key, (groupTotalsByKey.get(key) || 0) + total);
        if (gParts[0] === 'evidence') {
            hasEvidenceGroup = true;
            evidenceGroupTotal += total;
        }
    }
    if (hasEvidenceGroup) {
        groupTotalsByKey.set(JSON.stringify(['evidence']), evidenceGroupTotal);
    }
    let seq = 0;
    for (const item of Array.isArray(files) ? files : []) {
        const id = evidenceHandle(item?.id);
        if (!id) { continue; }
        const itemSeq = seq++;
        const segs = Array.isArray(item.parts) && item.parts.length
            ? item.parts.map(p => boundedText(String(p), 512))
            : [boundedText(String(item.name || item.label || ''), 512)];
        const dirParts = segs.slice(0, -1);
        const folderIds = Array.isArray(item.folder_ids) && item.folder_ids.length === dirParts.length
            ? item.folder_ids.map(evidenceHandle) : null;
        const itemRecency = typeof item.recency === 'number' && isFinite(item.recency) ? item.recency : itemSeq;
        let node = root;
        for (let i = 0; i < dirParts.length; i++) {
            const name = dirParts[i];
            const fid = folderIds ? folderIds[i] : '';
            const pathKey = JSON.stringify(dirParts.slice(0, i + 1));
            const key = fid || pathKey;
            let child = node.folders.get(key);
            if (!child) {
                const meta = fid && folderMeta && folderMeta[fid] ? folderMeta[fid] : null;
                const metaTotal = meta && typeof meta.total === 'number' && isFinite(meta.total) && meta.total >= 0 ? meta.total : null;
                const fallbackTotal = fid && groupTotalsById.has(fid) ? groupTotalsById.get(fid)
                    : (!fid && groupTotalsByKey.has(pathKey) ? groupTotalsByKey.get(pathKey) : null);
                const metaRecency = meta && typeof meta.recency === 'number' && isFinite(meta.recency)
                    ? meta.recency : itemRecency;
                child = {
                    type: 'folder',
                    id: fid,
                    key,
                    name,
                    modified: meta?.modified_ms ?? item.modified_ms,
                    folderCount: meta?.folders,
                    isRepository: i === 1 && dirParts[0] === 'evidence',
                    folders: new Map(),
                    files: [],
                    children: [],
                    shown: 0,
                    total: metaTotal !== null ? metaTotal : fallbackTotal,
                    recency: metaRecency,
                    seq: itemSeq,
                };
                node.folders.set(key, child);
            }
            child.shown += 1;
            if (itemRecency < child.recency) {
                child.recency = itemRecency;
                child.modified = item.modified_ms;
            }
            node = child;
        }
        node.files.push({
            type: 'file',
            id,
            name: boundedText(String(item.name || segs[segs.length - 1] || ''), 512),
            label: boundedText(String(item.label || segs.join('/')), 4096),
            size: typeof item.size === 'number' && isFinite(item.size) && item.size >= 0 ? item.size : null,
            kind: EVIDENCE_KINDS.has(item.kind) ? item.kind : 'evidence',
            path: item.bookmark === true && segs[0] === 'evidence' && segs.length > 1
                ? EVIDENCE_PATH + '/' + segs.slice(1).map(encodeURIComponent).join('/') : '',
            folderIds: folderIds || [],
            modified: item.modified_ms,
            recency: itemRecency,
            seq: itemSeq,
        });
    }
    const compareEntries = (a, b, isRoot) => {
        if (isRoot) {
            const aReport = a.type === 'folder' && a.name === 'reports' ? 0 : 1;
            const bReport = b.type === 'folder' && b.name === 'reports' ? 0 : 1;
            if (aReport !== bReport) { return aReport - bReport; }
        }
        if (a.recency !== b.recency) { return a.recency - b.recency; }
        if (a.name !== b.name) { return a.name < b.name ? -1 : 1; }
        if (a.type !== b.type) { return a.type === 'folder' ? -1 : 1; }
        return a.seq - b.seq;
    };
    const finalize = (node, isRoot) => {
        for (const child of node.folders.values()) {
            finalize(child, false);
        }
        const children = [...node.folders.values()].flatMap(child => {
            const wrapper = (isRoot && child.name === 'evidence')
                || (node.isRepository && child.name === 'analysts');
            return showRepositoryRoots && wrapper ? child.children : [child];
        });
        node.children = [...children, ...node.files].sort((a, b) => compareEntries(a, b, isRoot));
    };
    finalize(root, true);
    return root;
}

function evidenceRefusalText(code) {
    if (code === 'binary') { return 'Binary files cannot be previewed as text.'; }
    if (code === 'too_large') { return 'This file exceeds the 1 MiB preview limit.'; }
    if (code === 'not_allowed') { return 'This file cannot be previewed.'; }
    if (code === 'not_found') { return 'This file is no longer available. Refresh the list.'; }
    if (code === 'not_regular') { return 'Only regular files can be previewed.'; }
    return 'Preview could not be read (' + code + ').';
}

function folderCountLabel(node) {
    if (typeof node.total === 'number' && node.total > node.shown) {
        return node.shown + ' / ' + node.total;
    }
    return String(typeof node.total === 'number' ? node.total : node.shown);
}

function replaceNode(old, next) {
    if (!old) { return; }
    if (old.replaceWith) { old.replaceWith(next); }
    else if (old.parentNode) { old.parentNode.replaceChild(next, old); }
}

export async function startFiles(root, { embedded = false } = {}) {
    if (downloads.has(root)) { return downloads.get(root); }
    const scope = root.querySelector('[data-om-mount="files"]') || root;
    const framedDrawer = embedded && !root.closest('[data-page-root]');
    if (!framedDrawer) {
        if (!globalThis.CEUI) { await import('./om-ui.js'); }
        if (!globalThis.CESite) { await import('./om-site.js'); }
    }
    if (downloads.has(root)) { return downloads.get(root); }

    const kit = window.CEUI;
    const buttonClass = framedDrawer ? 'button secondary' : 'btn sm';
    let rows = [];
    let folder = '';
    let freeBytes = '';
    let sequence = 0;
    let evidenceSeq = 0;
    let previewSeq = 0;
    let all = embedded;
    let activeRoot = 'downloads';
    let evidenceLimit = EVIDENCE_DEFAULT_LIMIT;
    let evidenceLoaded = false;
    let evidenceTotal = null;
    let selectedEvidenceId = null;
    let openedFolders;
    let landingPath = '';
    let highlightLanding = false;

    function navigate(path) {
        if (embedded || path === location.pathname) { return; }
        history.pushState(null, '', path);
    }

    function icon(name, size = '') {
        if (!framedDrawer) { return window.CESite.nodes(kit.ic(name, size)); }
        if (name === 'copy') { return copyGlyph(); }
        const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
        const use = document.createElementNS(svg.namespaceURI, 'use');
        svg.setAttribute('class', 'button-icon');
        svg.setAttribute('viewBox', '0 0 16 16');
        svg.setAttribute('aria-hidden', 'true');
        use.setAttribute('href', '#viewer-icon-file');
        svg.append(use);
        return svg;
    }

    const choose = el('input', { id: 'pick', type: 'file', multiple: true, hidden: true });
    const free = el('span', { id: 'free' });
    const picker = el('button', { id: 'files-drop', type: 'button',
        class: framedDrawer ? 'button secondary file-input drop-zone' : 'drop-zone', 'aria-label': 'Upload files',
        onclick: () => choose.click() }, icon('up'), el('span', {}, el('b', { text: 'Tap to upload' }), ' or drop files', free));
    const tabs = el('div');
    const status = el('div', { id: 'files-status', role: 'status', 'aria-live': 'polite' });
    const pathForCopy = el('code', { class: 'secret', hidden: true });
    const uploads = el('ul', { id: 'uploads', class: 'data-list', 'aria-live': 'polite' });
    const total = el('span', { class: 'hd-n' });
    const heading = el('div', { class: 'panel-hd' },
        el('span', { class: 'hd-l' }, 'Downloads ', total), el('span', { class: 'hd-r', text: 'newest first' }));
    const list = el('div', { id: 'downloads', role: 'rowgroup' });
    const table = el('div', { class: 'data-list', role: 'table', 'aria-label': 'Downloads, newest first', tabindex: '0' }, list);
    const showing = el('span');
    const showAll = el('button', { type: 'button', class: 'btn sm', onclick: () => { all = !all; paintRows(); } });
    const foot = el('div', { class: 'panel-foot' }, showing, showAll);
    const refreshButton = el('button', { id: 'refresh', type: 'button', class: 'menu-item files-refresh-btn', text: 'Refresh',
        onclick: () => refreshActive() });
    const folderName = el('code', { id: 'folder' });
    const controls = el('div', { class: 'files-menu', hidden: true, 'aria-label': 'Files actions' },
        refreshButton, folderName);
    const downloadsPanel = el('section', { class: 'panel' }, heading, table, foot);
    const panelDownloads = el('div', {
        id: 'panel-downloads', role: 'tabpanel', 'aria-labelledby': 'root-downloads',
        class: framedDrawer ? 'panel-root-panel' : 'files-root-panel',
    }, choose, picker, status, pathForCopy, uploads, downloadsPanel);

    const evidenceStatusBox = el('div', { id: 'evidence-status', class: 'files-ev-status' });
    const evidenceSummary = embedded ? el('p', {
        id: 'evidence-summary',
        class: framedDrawer ? 'panel-evidence-summary text-muted' : 'kit-note panel-evidence-summary',
        hidden: true,
    }) : null;
    const evidenceTreeBox = el('div', { id: 'evidence-tree', class: 'panel-evidence-tree', 'aria-label': 'Evidence folders and files' });
    const evidenceTreePanel = framedDrawer
        ? el('div', { class: 'panel-evidence-tree-wrap' },
            el('div', { class: 'panel-evidence-head' },
                el('span', { class: 'panel-group text-muted', text: 'Evidence · newest first' }),
                el('span', { class: 'badge outline neutral panel-readonly-badge', text: 'Read-only' })),
            evidenceTreeBox)
        : el('section', { class: 'panel panel-evidence-tree-panel' },
            el('div', { class: 'panel-hd' },
                el('span', { class: 'hd-l', text: 'Evidence' }),
                el('span', { class: 'hd-r' }, icon('lock', 'ic-xs'), ' read-only')),
            evidenceTreeBox);

    const previewStatusBox = el('div', { id: 'evidence-preview-status', class: 'files-ev-status' });
    const previewTitleInit = el('h3', {
        id: 'evidence-preview-title',
        class: framedDrawer ? 'card-title panel-evidence-preview-title' : 'hd-l panel-evidence-preview-title',
        text: 'Preview',
    });
    const previewMetaInit = el('span', {
        id: 'evidence-preview-meta',
        class: framedDrawer ? 'card-meta panel-evidence-preview-meta text-muted' : 'hd-r panel-evidence-preview-meta',
        text: 'redacted preview',
    });
    const previewBodyInit = el('pre', {
        id: 'evidence-preview-body',
        class: framedDrawer ? 'panel-evidence-text text-prose' : 'panel-evidence-text code-view',
        tabindex: '0',
        text: 'Choose a file to preview its redacted text.',
    });
    const evidencePreviewPanel = el('section', {
        class: framedDrawer ? 'card panel-evidence-preview' : 'panel panel-evidence-preview',
        'aria-label': 'Evidence file preview',
    },
    el('div', { class: framedDrawer ? 'panel-evidence-preview-head' : 'panel-hd panel-evidence-preview-head' },
        previewTitleInit, previewMetaInit),
    previewStatusBox,
    previewBodyInit);

    const evidenceLayout = el('div', {
        class: framedDrawer ? 'panel-evidence-layout' : 'pair-row panel-evidence-layout',
    }, evidenceTreePanel, evidencePreviewPanel);
    const panelEvidence = el('div', {
        id: 'panel-evidence', role: 'tabpanel', 'aria-labelledby': 'root-evidence',
        class: framedDrawer ? 'panel-root-panel' : 'files-root-panel panel-root-panel',
        hidden: true,
    }, evidenceStatusBox, evidenceSummary, evidenceLayout);

    const main = el(embedded ? 'div' : 'main', {
        id: embedded ? null : 'main',
        class: framedDrawer ? 'panel-files' : 'dash files-view',
        tabindex: '-1',
    }, ...(embedded ? [tabs, panelDownloads, panelEvidence] : [panelDownloads, panelEvidence]));
    scope.replaceChildren(...(embedded ? [main] : [tabs, main]));
    if (!embedded) {
        const more = main.closest('.page')?.querySelector('.utb-more');
        if (more && typeof window.CESite?.setMoreExtras === 'function') {
            more.closest('.t-sel-wrap')?.append(controls);
            window.CESite.setMoreExtras(main, { label: 'Files', element: controls });
        }
    }

    function updateTopStatus() {
        if (embedded) { return; }
        window.CESite.setStatus(main, activeRoot === 'evidence'
            ? { subject: 'file', status: 'Evidence · read-only' }
            : { subject: 'file', status: rows.length + ' files' + (freeBytes ? ' · ' + freeBytes : '') });
    }

    function mountTabs() {
        if (framedDrawer) {
            const dlBtn = el('button', {
                id: 'root-downloads', type: 'button', class: 'tab panel-root-tab',
                role: 'tab', 'aria-controls': 'panel-downloads',
            }, 'Downloads ', el('span', { id: 'downloads-count', class: 'badge outline neutral panel-root-count' }));
            const evBtn = el('button', {
                id: 'root-evidence', type: 'button', class: 'tab panel-root-tab',
                role: 'tab', 'aria-controls': 'panel-evidence',
            }, 'Evidence ', el('span', { id: 'evidence-count', class: 'badge outline neutral panel-root-count' }));
            tabs.append(el('div', { class: 'tabs panel-roots', role: 'tablist', 'aria-label': 'File roots' }, dlBtn, evBtn));
        } else {
            const roots = [['downloads', 'Downloads', 'up', '0'], ['evidence', 'Evidence', 'file', 'read-only']];
            const frag = window.CESite.nodes(kit.tabStrip('File roots', roots, activeRoot));
            const buttons = frag.querySelectorAll('[role="tab"]');
            roots.forEach(([key], index) => {
                const button = buttons[index];
                button.id = 'root-' + key;
                button.setAttribute('aria-controls', 'panel-' + key);
                button.querySelector('.cnt').id = key + '-count';
            });
            if (!embedded) { frag.firstElementChild.append(el('span', { class: 'sub-note', hidden: true })); }
            tabs.append(frag);
        }
        const tablist = tabs.querySelector('[role="tablist"]');
        tablist.id = 'files-roots';
        tablist.addEventListener('keydown', onTabKeydown);
        for (const key of ['downloads', 'evidence']) {
            tabs.querySelector('#root-' + key).addEventListener('click', () => selectRoot(key));
        }
    }

    function renderTabs() {
        for (const [key, label, count] of [['downloads', 'Downloads', rows.length], ['evidence', 'Evidence', evidenceTotal]]) {
            const button = tabs.querySelector('#root-' + key);
            const badge = tabs.querySelector('#' + key + '-count');
            const selected = key === activeRoot;
            button.setAttribute('aria-selected', String(selected));
            button.tabIndex = selected ? 0 : -1;
            badge.textContent = key === 'evidence' && !embedded ? 'read-only'
                : count === null ? (framedDrawer ? '' : 'read-only') : String(count);
            if (framedDrawer) { badge.hidden = count === null; }
            else { button.setAttribute('aria-label', label + ', ' + badge.textContent); }
        }
        const note = tabs.querySelector('.sub-note');
        if (note) {
            note.textContent = activeRoot === 'downloads' ? freeBytes : 'read-only · redacted';
            note.hidden = !note.textContent;
        }
    }

    function onTabKeydown(ev) {
        if (ev.key === 'ArrowRight' || ev.key === 'ArrowLeft') {
            ev.preventDefault();
            selectRoot(activeRoot === 'downloads' ? 'evidence' : 'downloads', { focus: true });
        } else if (ev.key === 'Home') {
            ev.preventDefault();
            selectRoot('downloads', { focus: true });
        } else if (ev.key === 'End') {
            ev.preventDefault();
            selectRoot('evidence', { focus: true });
        }
    }

    // ---------- downloads ----------

    function row(item) {
        const name = filename(item);
        const state = item.state;
        const done = state === 'complete';
        const [head, tail] = splitName(name);
        const size = fileSize(item.size);
        const at = finishedAt(item);
        const date = done && at !== null ? shortTime(at) : null;
        const details = framedDrawer ? [size, date] : [date, size];
        if (!done) { details.push(Object.hasOwn(STATES, state) ? STATES[state] : 'state unknown'); }
        const save = done
            ? el('a', { class: buttonClass, download: name, 'aria-label': 'Download ' + name, text: 'Download' })
            : el('button', { type: 'button', class: buttonClass, disabled: true, text: 'Download' });
        // The validated name is one encoded segment of this same-origin URL.
        if (done) { save.href = '/files/download/' + encodeURIComponent(name); }
        const nameLabel = el('strong', { class: framedDrawer ? 'panel-name text-prose' : 't-h file-name' },
            el('span', { class: framedDrawer ? 'panel-name-head' : 'file-name-start', text: head }),
            tail ? el('span', { class: framedDrawer ? 'panel-name-tail' : 'file-name-end', text: tail }) : null);
        const copy = el('button', { type: 'button', class: framedDrawer ? buttonClass : 'btn ghost file-name-copy',
            disabled: !folder, 'aria-label': 'Copy the path of ' + name },
            framedDrawer ? icon('copy', 'ic-sm') : nameLabel);
        copy.addEventListener('click', async () => {
            const path = folder.replace(/\/+$/, '') + '/' + name;
            if (await copyFrom(copy, path)) { return; }
            status.textContent = 'The browser refused the clipboard. The path is below.';
            pathForCopy.textContent = path;
            pathForCopy.hidden = false;
        });
        return el('div', { class: framedDrawer ? 'panel-row panel-file' : 'data-row panel-file', role: 'row' },
            el('span', { class: framedDrawer ? 'panel-who' : 'wt-left', role: 'cell' },
                framedDrawer ? null : icon('file', 'ic-xs'),
                framedDrawer ? nameLabel : copy,
                el('span', { class: framedDrawer ? 'panel-meta' : 'wt-when', text: details.filter(Boolean).join(' · ') })),
            el('span', { class: 'dlg-acts', role: 'cell' }, save, framedDrawer ? copy : null));
    }

    function paintRows() {
        const visible = all ? rows : rows.slice(0, PREVIEW_ROWS);
        list.replaceChildren(...visible.map(row));
        if (!visible.length) {
            list.append(el('div', { class: 'kit-note', role: 'row' }, el('span', { role: 'cell', text: 'No downloads yet.' })));
        }
        total.textContent = rows.length + (rows.length === 1 ? ' file' : ' files');
        foot.hidden = embedded || rows.length <= PREVIEW_ROWS;
        showing.textContent = 'Showing ' + visible.length + ' of ' + rows.length;
        showAll.textContent = all ? 'Show fewer' : 'Show all ' + rows.length;
    }

    async function loadDownloads() {
        const request = ++sequence;
        list.setAttribute('aria-busy', 'true');
        try {
            const response = await api('GET', '/api/files', undefined, undefined, scope);
            if (request !== sequence) { return; }
            rows = newestFirst(response.downloads).filter(filename);
            folder = typeof response.folder === 'string' && response.folder.length <= 4096 ? response.folder : '';
            freeBytes = Number.isSafeInteger(response.free_bytes) && response.free_bytes >= 0 ? bytes(response.free_bytes) + ' free' : '';
            free.textContent = freeBytes ? ' · ' + freeBytes : '';
            if (!embedded) {
                folderName.textContent = folder || '—';
            }
            renderTabs();
            updateTopStatus();
            status.textContent = '';
            pathForCopy.hidden = true;
            pathForCopy.textContent = '';
            paintRows();
        } catch (error) {
            if (request === sequence) { status.textContent = 'Downloads could not be read (' + error.code + ').'; }
        } finally {
            if (request === sequence) { list.removeAttribute('aria-busy'); }
        }
    }

    // ---------- read-only redacted evidence root ----------

    function evidenceStatus(tone, text) {
        evidenceStatusBox.replaceChildren();
        if (text) {
            evidenceStatusBox.append(el('p', {
                class: framedDrawer ? 'alert ' + tone : 'alert ' + (tone === 'warning' ? 'warn' : tone),
                role: tone === 'danger' ? 'alert' : 'status',
                text,
            }));
        }
    }

    function previewStatus(tone, text) {
        previewStatusBox.replaceChildren();
        if (text) {
            previewStatusBox.append(el('p', {
                class: framedDrawer ? 'alert ' + tone : 'alert ' + (tone === 'warning' ? 'warn' : tone),
                role: tone === 'danger' ? 'alert' : 'status',
                text,
            }));
        }
    }

    function setEvidenceTitle(text, label = '') {
        replaceNode(scope.querySelector('#evidence-preview-title'), el('h3', {
            id: 'evidence-preview-title',
            class: framedDrawer ? 'card-title panel-evidence-preview-title' : 'hd-l panel-evidence-preview-title',
            'data-tip': label || null,
            text,
        }));
    }

    function setEvidenceMeta(text) {
        replaceNode(scope.querySelector('#evidence-preview-meta'), el('span', {
            id: 'evidence-preview-meta',
            class: framedDrawer ? 'card-meta panel-evidence-preview-meta text-muted' : 'hd-r panel-evidence-preview-meta',
            text,
        }));
    }

    function setEvidenceBody(text, preview = false) {
        const body = el('pre', {
            id: 'evidence-preview-body',
            class: framedDrawer ? 'panel-evidence-text text-prose' : 'panel-evidence-text code-view',
            tabindex: '0',
        });
        if (preview && !framedDrawer) {
            text.split('\n').forEach((line, index) => {
                const highlighted = line.split(/(\[REDACTED[^\]\r\n]*\])/g).map((part, i) =>
                    i % 2 ? el('span', { class: 'redact', text: part }) : part);
                if (index) { body.append(el('span', { class: 'ev-newline', hidden: true, text: '\n' })); }
                body.append(el('span', { class: /^#{1,6}\s/.test(line) ? 'l h' : 'l' }, ...highlighted));
            });
        } else {
            body.append(text);
        }
        replaceNode(scope.querySelector('#evidence-preview-body'), body);
    }

    function updateSelectedEvidence() {
        for (const button of evidenceTreeBox.querySelectorAll('.panel-ev-file')) {
            const selected = button.getAttribute('data-evidence-id') === selectedEvidenceId;
            if (framedDrawer) {
                button.className = selected ? 'button secondary panel-ev-file' : 'button tertiary panel-ev-file';
            } else {
                button.classList.toggle('is-selected', selected);
                if (selected) { button.setAttribute('aria-current', 'true'); }
                else { button.removeAttribute('aria-current'); }
            }
            button.setAttribute('aria-pressed', selected ? 'true' : 'false');
        }
    }

    async function openEvidenceFile(file, { bookmark = false, arrive = false, preview } = {}) {
        if (bookmark) {
            landingPath = file.path;
            highlightLanding = false;
            navigate(file.path || EVIDENCE_PATH);
        }
        selectedEvidenceId = file.id;
        for (const other of evidenceTreeBox.querySelectorAll('.panel-ev-file[data-arrived]')) {
            other.removeAttribute('data-arrived');
        }
        updateSelectedEvidence();
        const seq = ++previewSeq;
        setEvidenceTitle(embedded ? file.label : file.name, embedded ? '' : file.label);
        setEvidenceMeta(embedded ? fileSize(file.size) : 'redacted preview');
        previewStatus('', '');
        setEvidenceBody('Loading…');
        try {
            const doc = preview ?? await api('GET', '/api/evidence/file?id=' + encodeURIComponent(file.id), undefined, undefined, scope);
            if (seq !== previewSeq) { return; }
            const label = boundedText(doc.label, 4096) || file.label;
            setEvidenceTitle(embedded ? label : file.name, embedded ? '' : label);
            setEvidenceMeta((embedded ? fileSize(file.size) : 'redacted preview') + (doc.truncated ? ' · truncated' : ''));
            setEvidenceBody(typeof doc.text === 'string' ? doc.text : '', true);
            if (arrive) {
                const leaf = evidenceTreeBox.querySelector('[data-evidence-id="' + file.id + '"]');
                leaf?.setAttribute('data-arrived', '');
                leaf?.addEventListener('animationend', () => leaf.removeAttribute('data-arrived'), { once: true });
                leaf?.scrollIntoView({ block: 'nearest', inline: 'nearest' });
            }
            if (bookmark || arrive) {
                await markEvidencePostRead(doc.read_proof, scope);
            }
        } catch (e) {
            if (seq !== previewSeq) { return; }
            setEvidenceBody('');
            const tone = e.code === 'binary' || e.code === 'too_large' || e.code === 'not_regular' ? 'warning' : 'danger';
            previewStatus(tone, evidenceRefusalText(e.code));
        }
    }

    function renderEvidenceFile(file, depth = 0) {
        const selected = file.id === selectedEvidenceId;
        const levelClass = !framedDrawer ? (depth >= 2 ? ' l2' : depth === 1 ? ' l1' : '') : '';
        return el('li', { class: 'panel-ev-item' },
            el('button', {
                type: 'button',
                class: framedDrawer
                    ? (selected ? 'button secondary panel-ev-file' : 'button tertiary panel-ev-file')
                    : ('ft-row' + levelClass + ' panel-ev-file' + (selected ? ' is-selected' : '')),
                'data-evidence-id': file.id,
                'aria-pressed': selected ? 'true' : 'false',
                'aria-current': !framedDrawer && selected ? 'true' : null,
                onclick: () => openEvidenceFile(file, { bookmark: true }),
            },
            framedDrawer ? null : icon('file', 'ic-xs'),
            el('span', { class: framedDrawer ? 'panel-ev-file-name text-prose' : 'ft-n panel-ev-file-name', text: file.name }),
            el('span', { class: framedDrawer ? 'panel-ev-file-meta text-muted' : 'ft-m panel-ev-file-meta', text: (file.modified == null ? '' : shortTime(file.modified) + ' · ') + fileSize(file.size) })));
    }

    function renderEvidenceFolder(node, depth = 0) {
        const items = el('ul', { class: 'panel-ev-items' });
        for (const entry of node.children) {
            if (entry.type === 'folder') {
                items.append(el('li', { class: 'panel-ev-branch' }, renderEvidenceFolder(entry, depth + 1)));
            } else {
                items.append(renderEvidenceFile(entry, depth + 1));
            }
        }
        if (!framedDrawer && depth > 0) {
            const open = embedded || openedFolders.has(node.key);
            const partial = typeof node.total === 'number' && node.total > node.shown;
            const time = !embedded && node.modified != null ? shortTime(node.modified) : '';
            const levelClass = depth >= 2 ? ' l2' : ' l1';
            items.hidden = !open;
            const head = el('button', {
                type: 'button',
                class: 'ft-row' + levelClass + ' panel-ev-folder-head panel-ev-task',
                'aria-expanded': String(open),
                onclick: () => {
                    if (embedded) { return; }
                    const next = items.hidden;
                    items.hidden = !next;
                    head.setAttribute('aria-expanded', String(next));
                    if (next) { openedFolders.add(node.key); }
                    else { openedFolders.delete(node.key); }
                },
            },
            el('span', { class: 'ft-n panel-ev-folder-name', text: node.name }),
            el('span', { class: 'ft-m' },
                partial ? el('span', { class: 'panel-ev-count', text: folderCountLabel(node) }) : null,
                partial && time ? ' · ' + time : time));
            return el('div', { class: 'panel-ev-sub', 'data-folder-id': node.id || null }, head, items);
        }
        const repository = !framedDrawer && node.isRepository;
        const taskCount = repository && Number.isInteger(node.folderCount) && node.total === node.shown;
        const tasks = taskCount ? node.children.filter(entry => entry.type === 'folder').length : null;
        const count = tasks === null ? folderCountLabel(node) : tasks + (tasks === 1 ? ' task' : ' tasks');
        const time = !embedded && !repository && node.modified != null ? shortTime(node.modified) : '';
        return el('details', {
            class: 'panel-ev-folder', open: embedded || openedFolders.has(node.key),
            'data-folder-id': node.id || null,
            ontoggle: event => {
                if (!event.currentTarget.isConnected || embedded) { return; }
                if (event.currentTarget.open) { openedFolders.add(node.key); }
                else { openedFolders.delete(node.key); }
            },
        },
            el('summary', { class: framedDrawer ? 'panel-ev-folder-head' : 'ft-row panel-ev-folder-head' },
                framedDrawer ? null : icon('down', 'ic-xs'),
                el('span', { class: framedDrawer ? 'panel-ev-folder-name text-prose' : 'ft-n panel-ev-folder-name' },
                    repository ? window.CESite.nodes(kit.repo(node.name)) : node.name),
                el('span', { class: framedDrawer ? 'badge outline neutral' : 'ft-m' },
                    el('span', { class: 'panel-ev-count', text: count }), time ? ' · ' + time : '')),
            items);
    }

    async function loadEvidence() {
        const seq = ++evidenceSeq;
        const requested = landingPath;
        const previewAtLoad = previewSeq;
        evidenceTreeBox.setAttribute('aria-busy', 'true');
        try {
            const path = evidenceLimit === EVIDENCE_DEFAULT_LIMIT ? '/api/evidence' : '/api/evidence?limit=' + evidenceLimit;
            const doc = await api('GET', path, undefined, undefined, scope).catch(error => {
                if (!requested) { throw error; }
                return { listError: error };
            });
            if (seq !== evidenceSeq) { return; }
            evidenceLoaded = !doc.listError;
            const files = Array.isArray(doc.files) ? doc.files : [];
            const groups = Array.isArray(doc.groups) ? doc.groups : [];
            const folders = doc.folders && typeof doc.folders === 'object' ? doc.folders : null;
            const count = typeof doc.total === 'number' && isFinite(doc.total) && doc.total >= 0 ? doc.total : files.length;
            const unreadable = typeof doc.unreadable === 'number' && isFinite(doc.unreadable) && doc.unreadable >= 0 ? doc.unreadable : 0;
            const summary = boundedText(doc.summary, 4096);
            evidenceTotal = typeof doc.total === 'number' && isFinite(doc.total) && doc.total >= 0 ? count : null;
            renderTabs();
            updateTopStatus();
            if (evidenceSummary) {
                evidenceSummary.textContent = summary;
                evidenceSummary.hidden = !summary;
            }
            if (doc.listError) {
                evidenceStatus('danger', 'Evidence list could not be read.');
            } else if (unreadable > 0) {
                evidenceStatus('warning', summary || (unreadable + ' folder(s) not readable.'));
            } else {
                evidenceStatus('', '');
            }
            let preview;
            let tree = buildEvidenceTree(files, groups, folders, { showRepositoryRoots: !embedded });
            let picked;
            if (!embedded) {
                const leaves = node => node.children.flatMap(entry => entry.type === 'file' ? [entry] : leaves(entry));
                const entries = leaves(tree);
                picked = requested ? entries.find(file => file.path === requested) : entries.find(file => file.id === selectedEvidenceId)
                    || entries.find(file => file.kind === 'evidence') || entries[0];
                const target = !picked && parseEvidenceDeepLink(requested);
                if (target && requested === landingPath && previewAtLoad === previewSeq) {
                    preview = await api('GET', '/api/evidence/file?path=' + encodeURIComponent(target.relPath),
                        undefined, undefined, scope).catch(() => null);
                    if (seq !== evidenceSeq) { return; }
                    if (preview?.ok === true && evidenceHandle(preview.id)) {
                        if (!files.some(file => file.id === preview.id)) {
                            tree = buildEvidenceTree([...files, { ...preview, kind: 'evidence', recency: -1 }],
                                groups, folders, { showRepositoryRoots: true });
                        }
                        picked = leaves(tree).find(file => file.id === preview.id);
                    }
                }
                if (requested !== landingPath || previewAtLoad !== previewSeq || activeRoot !== 'evidence') {
                    picked = null;
                } else if (requested && !picked) {
                    ++previewSeq;
                    selectedEvidenceId = null;
                    setEvidenceTitle('Preview');
                    setEvidenceMeta('redacted preview');
                    setEvidenceBody('');
                    previewStatus('warning', 'The linked evidence file is unavailable.');
                }
                if (highlightLanding && picked) {
                    openedFolders = new Set(picked.folderIds);
                } else if (!openedFolders) {
                    openedFolders = new Set(tree.children.filter(entry => entry.type === 'folder').map(node => node.key));
                    const firstProject = tree.children.find(entry => entry.isRepository);
                    const openBranch = node => {
                        openedFolders.add(node.key);
                        node.children.filter(entry => entry.type === 'folder').forEach(openBranch);
                    };
                    if (firstProject) { openBranch(firstProject); }
                }
                picked?.folderIds.forEach(id => openedFolders.add(id));
            }
            evidenceTreeBox.replaceChildren();
            if (!tree.children.length) {
                evidenceTreeBox.append(el('p', {
                    class: framedDrawer ? 'panel-empty text-muted' : 'kit-note panel-empty',
                    text: summary || 'No evidence or reports recorded yet.',
                }));
                return;
            }
            for (const entry of tree.children) {
                if (entry.type === 'folder') {
                    evidenceTreeBox.append(renderEvidenceFolder(entry));
                } else {
                    evidenceTreeBox.append(el('ul', { class: 'panel-ev-items' }, renderEvidenceFile(entry)));
                }
            }
            if (picked) {
                const arrive = highlightLanding;
                highlightLanding = false;
                openEvidenceFile(picked, { arrive, preview });
            }
            if (doc.truncated && evidenceLimit < EVIDENCE_MAX_LIMIT) {
                const nextLimit = Math.min(evidenceLimit * 2, count || EVIDENCE_MAX_LIMIT, EVIDENCE_MAX_LIMIT);
                evidenceTreeBox.append(el('button', {
                    type: 'button',
                    class: framedDrawer ? 'button secondary panel-ev-more' : 'btn sm panel-ev-more',
                    text: 'Show more (' + files.length + ' of ' + count + ')',
                    onclick: () => { evidenceLimit = nextLimit; loadEvidence(); },
                }));
            }
        } catch (e) {
            if (seq !== evidenceSeq) { return; }
            evidenceTreeBox.replaceChildren();
            evidenceStatus('danger', 'Evidence could not be read (' + e.code + ').');
        } finally {
            if (seq === evidenceSeq) { evidenceTreeBox.removeAttribute('aria-busy'); }
        }
    }

    function selectRoot(next, { focus = false, restore = false } = {}) {
        activeRoot = next === 'evidence' ? 'evidence' : 'downloads';
        if (activeRoot === 'downloads') { ++previewSeq; }
        const isDownloads = activeRoot === 'downloads';
        if (!restore) {
            landingPath = '';
            navigate(isDownloads ? '/files' : EVIDENCE_PATH);
        }
        clearDropMark();
        panelDownloads.hidden = !isDownloads;
        panelEvidence.hidden = isDownloads;
        renderTabs();
        updateTopStatus();
        if (!isDownloads && (!evidenceLoaded || restore)) {
            loadEvidence();
        }
        if (focus) {
            scope.querySelector(isDownloads ? '#root-downloads' : '#root-evidence')?.focus();
        }
    }

    // ---------- uploads (Downloads root only) ----------

    function upload(file) {
        const progress = el('progress', { max: Math.max(1, file.size), value: 0, 'aria-label': 'Uploading ' + file.name });
        const label = el('span', { text: file.name + ' · waiting' });
        const line = el('li', { class: 'data-row' }, label, progress);
        uploads.append(line);
        return new Promise(resolve => {
            const xhr = new XMLHttpRequest();
            xhr.open('POST', '/api/files/upload');
            xhr.setRequestHeader('X-OM-CSRF', csrf);
            xhr.setRequestHeader('X-OM-Filename', encodeURIComponent(file.name));
            xhr.setRequestHeader('Content-Type', 'application/octet-stream');
            xhr.upload.addEventListener('progress', event => {
                progress.value = event.loaded;
                label.textContent = file.name + ' · ' + fileSize(event.loaded) + ' of ' + fileSize(file.size);
            });
            function end(text, done = false) {
                label.textContent = file.name + ' · ' + text;
                progress.remove();
                if (done) { setTimeout(() => line.remove(), 4000); }
                resolve();
            }
            xhr.addEventListener('load', () => {
                let response = {};
                try { response = JSON.parse(xhr.responseText) || {}; } catch { /* no response body */ }
                if (xhr.status === 200 && response.complete) {
                    end(response.name && response.name !== file.name ? 'saved as ' + response.name : 'saved', true);
                } else if (xhr.status === 403) {
                    end('not allowed: reload the page');
                } else {
                    end('not completed (' + (response.code || xhr.status) + ')'
                        + (response.received === undefined ? '' : ': ' + fileSize(response.received) +
                            ' of ' + fileSize(response.expected) + ' arrived; nothing was kept')
                        + (response.code === 'no_space' ? ': only ' + fileSize(response.free_bytes) + ' free' : ''));
                }
            });
            xhr.addEventListener('error', () => end('interrupted: partial, not saved; upload it again'));
            xhr.addEventListener('abort', () => end('cancelled: partial, not saved'));
            xhr.send(file);
        });
    }

    async function send(files) {
        if (!files.length || activeRoot !== 'downloads') { return; }
        banner('', scope);
        try {
            for (const file of files) { await upload(file); }
        } finally {
            await loadDownloads();
        }
    }

    function refreshActive() {
        return activeRoot === 'evidence' ? loadEvidence() : loadDownloads();
    }

    choose.addEventListener('change', () => {
        const selected = Array.from(choose.files || []);
        choose.value = '';
        send(selected);
    });
    const drawer = embedded ? root.closest('#files-drawer') : null;
    const area = embedded ? root.closest('#drawer-layer') || root : document.body;
    let dragDepth = 0;
    const clearDropMark = () => {
        dragDepth = 0;
        if (framedDrawer) { picker.classList.replace('file-input-button', 'button'); }
        picker.removeAttribute('data-drop-target');
    };
    const markDropTarget = () => {
        // The retained theme's secondary-button hover overrides the drop tint. Use its file-input face during the drag.
        if (framedDrawer) { picker.classList.replace('button', 'file-input-button'); }
        picker.setAttribute('data-drop-target', '');
    };
    const fileDrag = event => Array.from(event.dataTransfer?.types || []).includes('Files');
    area.addEventListener('dragenter', event => {
        if (!fileDrag(event)) { return; }
        event.preventDefault();
        if (drawer?.hidden || activeRoot !== 'downloads') { clearDropMark(); return; }
        dragDepth++;
        markDropTarget();
    });
    area.addEventListener('dragover', event => {
        if (!fileDrag(event)) { return; }
        event.preventDefault();
        if (drawer?.hidden || activeRoot !== 'downloads') {
            event.dataTransfer.dropEffect = 'none';
            clearDropMark();
            return;
        }
        event.dataTransfer.dropEffect = 'copy';
        markDropTarget();
    });
    area.addEventListener('dragleave', event => {
        if (!fileDrag(event)) { return; }
        if (activeRoot !== 'downloads') { clearDropMark(); return; }
        if (--dragDepth <= 0) { clearDropMark(); }
    });
    area.addEventListener('drop', event => {
        if (!fileDrag(event)) { return; }
        event.preventDefault();
        clearDropMark();
        if (drawer?.hidden || activeRoot !== 'downloads') { return; }
        send(Array.from(event.dataTransfer.files || []));
    });

    function restore() {
        if (embedded) { return; }
        const path = location.pathname;
        const isFile = path.startsWith(EVIDENCE_PATH + '/');
        const nextRoot = isFile || path === EVIDENCE_PATH ? 'evidence' : 'downloads';
        const nextPath = isFile ? path : '';
        if (nextRoot === activeRoot && nextPath === landingPath) { return; }
        highlightLanding = isFile;
        landingPath = nextPath;
        if (!isFile) { selectedEvidenceId = null; }
        selectRoot(nextRoot, { restore: true });
    }

    mountTabs();
    renderTabs();
    if (!embedded) { window.addEventListener('popstate', restore); }
    if (!embedded && location.pathname.startsWith(EVIDENCE_PATH)) { restore(); }
    const controller = { refresh: refreshActive, restore, ready: loadDownloads() };
    downloads.set(root, controller);
    return controller;
}

if (globalThis.CESite) {
    window.CESite.mount('files', async target => (await startFiles(target)).ready);
}
