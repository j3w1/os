// The Browser page: the live desktop through noVNC, the controls, status, sign-in waits and the Password Manager
// panel (panel.js).
//
// What the page does with control is only presentation: while the owner does not hold control, the
// server drops every input message before it reaches the desktop (docs/browser/BROWSER-UI.md), whatever this
// page or a modified copy of it sends.

import RFB from '../novnc/core/rfb.js';
import KeyTable from '../novnc/core/input/keysym.js';
import keysyms from '../novnc/core/input/keysymdef.js';
import { releaseCapture } from '../novnc/core/util/events.js';
import { api as request, banner as showBanner, clear, copyCode, copyStatusIn, el, events, pick, show, tipAddsInfo, when } from './common.js';
import { startPanel } from './panel.js';
import { startShell } from './shell.js';
import { phonePath, pushPath } from './routes.js';
import * as presenceTools from './presence.js';

const { AGENTS_CONTROL, FirstInput, controlCountdown, startPresence } = presenceTools;

const viewerRoot = document;
const api = (method, path, body, signal) => request(method, path, body, signal, viewerRoot);
const banner = text => showBanner(text, viewerRoot);
const $ = id => document.getElementById(id);
// #334: a page reloaded once because its session expired carries the exact fragment #om-reauth. It is read here and
// removed at once (bookmarks and copies never carry it); such a page never reloads by itself again.
const reauthed = location.hash === '#om-reauth';
if (reauthed) {
    try { history.replaceState(null, '', location.pathname + location.search); } catch (e) { /* the fragment stays */ }
}
// boot.js (loaded before this module) shows startup errors and shares their three-report limit; absent, this page
// reports on its own within the same limit.
const boot = globalThis.__ceBoot || null;
let startupReports = 0;

// A failing optional part of the page (the panel, the shell, presence, the bar, gestures) is shown and reported, and
// the page goes on without it: it never keeps the desktop or the status stream from starting (#334).
function startupFailed(name, error) {
    let message = '';
    try {     // a thrown value whose string conversion throws (no prototype, a throwing toString) says nothing more
        const said = error !== null && typeof error === 'object' && 'message' in error ? error.message : error;
        message = said === undefined || said === null ? '' : String(said);
    } catch (e) { message = ''; }
    message = message.replace(/[?#]\S+/g, '').replace(/[\u0000-\u001f\u007f-\u009f\s]+/g, ' ').trim().slice(0, 300)
        || 'an unknown error';      // no query or fragment of any URL, absolute or relative
    banner('Part of the page failed to start (' + name + '): ' + message + '. Reload the page to try again.');
    const file = new URL(import.meta.url).pathname;
    if (boot) { boot.report(message, file, 0, 0); return; }
    if (startupReports >= 3) { return; }
    startupReports += 1;
    api('POST', '/api/client-error', { message, file, line: 0, column: 0 }).catch(() => { /* not delivered */ });
}

function optional(name, start, fallback) {
    try { return start(); } catch (e) { startupFailed(name, e); return fallback; }
}
const instanceTitle = document.title;
const desktopName = document.querySelector('meta[name="om-desktop-name"]')?.content;
const screen = $('screen');
const screenMsg = $('screen-msg');
const kitPage = $('viewer-bar')?.dataset?.viewerKit !== undefined;   // data-viewer-kit: the renovation Browser page
// The kit's one state in the bar: its tone class and its glyph (BUILD-FIDELITY 2.3).
function paintState(state) {
    const tone = state === 'working' ? 'info' : state === 'loading' ? 'neutral' : state;
    $('control-state').className = 'st p-' + tone;
    $('control-state-glyph').className = 'sg t-' + tone + ' g-' + state;
}
const kbdInput = $('kbd-input');
const FILL = '________';
// How long the page waits after releasing held keys before it asks to resume: the releases travel on the desktop's
// WebSocket and the resume on its own request. The relay also forwards releases of this viewer's held keys after control.
const RELEASE_SETTLE_MS = 150;

let rfb = null;
let resizeTimer = null;
let resizeHostSize = null;
let hostResizePending = false;
let control = false;
let viewerActive = viewerRoot.isConnected !== false;
let checkingControl = false;
// Fit to screen by default on every device (#526, reversing #305). Choosing Actual size is kept in a host-only
// preference cookie for the viewer's host, like the bar pin; Web Storage stays unused.
const VIEW_COOKIE = '__Host-ce-viewer-view';
let fit = true;
try { fit = !(document.cookie || '').split(';').some(item => item.trim() === VIEW_COOKIE + '=actual'); } catch (e) { fit = true; }
// Pinch zoom changes only the local view. It never sends input or resizes the desktop.
let zoom = 1;
let pinching = false;
let keepCentre = null;          // the desktop point a resize keeps in the middle of a zoomed view
const ZOOM_MAX = 4;
// Watching on touch, a tap's offer of control waits this long for a second tap when a double-tap does something here.
const DOUBLE_TAP_WAIT_MS = 300;
const DOUBLE_TAP_SLOP = 40;
let pendingOffer = null;        // a watching tap's held offer: {timer, attempt} (attempt: its held first input, if any)
let touchTap = null;            // the touch sequence that has just ended was one tap on the desktop: {x, y, at}
let lastTap = null;             // the last such tap while watching, for a double-tap
let overlayTap = false;         // a watching touch the takeover prompt answers when it ends as a tap
let retry = 1000;
let retryTimer = null;
let reconnectFocus = false;
let lastStatus = null;
let attentionShown = false;
const modifiers = new Set();
let passwordManager = null;
let filesManager = null;
let pendingProposals = null;
let pendingWaits = 0;
let takeoverOpen = false;
let takeoverBusy = false;
let watchOnly = false;
let surfaceVisit = 0;                  // changes on viewer visibility changes
let confirmedUntil = 0;
const DESKTOP_FOCUS_MESSAGE = 'Focus the connected desktop before taking control.';
const swallowedKeys = new Set();
let swallowedMouse = false;
let swallowedTouch = false;
let deferredRequest = null;
const requestCards = new Map();
let currentDrawer = null;
const drawerBackground = new Map();
const BAR_PIN_COOKIE = '__Host-ce-viewer-bar-pin';
const touchBar = globalThis.matchMedia?.('(hover: none) and (pointer: coarse)').matches;
let pinnedBar = true;
// Take control and Resume agents share one place (#526): the second tap of a double tap, within half a second of the
// first activation, never acts on the one that has just appeared there.
let primaryAt = -Infinity;
const DOUBLE_TAP_MS = 500;
function secondTap(e) {
    const now = performance.now();
    const repeated = now - primaryAt < DOUBLE_TAP_MS && (e.pointerType === 'touch' || e.detail >= 2);
    if (!repeated) { primaryAt = now; }
    return repeated;
}
let barTimer = null;
let presenceReady = false;
let needsConfirmation = false;
let desktopConnected = false;
let lastInputReport = -Infinity;
let countdown = null;
let resumeDetail = null;
let statusEpoch = 0;
let inputEpoch = 0;
let statusSample = -Infinity;
let statusGeneration = 0;
let refreshGeneration = 0;
const mounts = new Map();

// How long a held-back paste key waits for the browser's paste event; without one the desktop pastes its own
// clipboard, as it did before.
const PASTE_WAIT_MS = 300;
const TOUCH_TAP_SLOP = 50;
const TOUCH_TAP_MS = 1000;
// The modifiers that turn Ctrl+V into another shortcut: they go up around the paste and down again after it, as
// they were (noVNC sends a Mac's Cmd as the Alt_L keysym with Cmd's scancode, which the desktop applies as Super).
const CHORD_BLOCKERS = ['Alt_L', 'Alt_R', 'Meta_L', 'Meta_R', 'Super_L', 'Super_R', 'ISO_Level3_Shift'];
// The keys whose release ends a paste key's gesture: a Mac sends no release for a key pressed with Cmd.
const PASTE_MODIFIER_CODE = /^(Control|Meta|OS|Shift)(Left|Right)$/;
let controlPeriod = 0;          // grows each time the owner gains control: a paste belongs to one period
let paste = null;               // the one pending paste: {rfb, period, timer, done, fellBack, ended}
// The paste key the page took from noVNC, while it is held: {code, attempt}. A paste event that comes while it is
// held answers that key, and never pastes twice. Once it goes up (or its Ctrl, Cmd or Shift does), another key goes
// down, a pointer or touch starts, or the window gains focus, a paste event is a paste of its own.
let held = null;
let pointerAttempt = null;
let touchAttempt = null;
let watchMouse = null;
let desktopTouch = null;
let watchPanEnabled = false;
let mouseSuppressedUntil = -Infinity;
// The session behind this page ended (a controller restart): the page reloads once, or says so (#334).
let probing = false;
let sessionGone = false;
const firstInput = new FirstInput({ take: () => presence.input(confirmationActive()),
    valid: () => !currentDrawer && !takeoverOpen && !takeoverBusy && !watchOnly && presenceReady && desktopConnected && Boolean(rfb) &&
        presence.focused() && firstInput.pending?.sameDesktopPoint?.() !== false,
    owned: () => control && presenceReady && !currentDrawer && !takeoverOpen && !takeoverBusy && !watchOnly,
    inputFocused: () => presence.focused(),
    release: releaseHeld,
    grant: (epoch) => {
        confirmInputEpoch(epoch);
        needsConfirmation = false; checkingControl = false; setControl(true);
        // Applying the view mode at grant can clamp the viewport before FirstInput drains the click.
        if (firstInput.pending?.sameDesktopPoint?.() === false) { firstInput.cancel(); }
    },
    failed: (error) => {
        if (error?.code === 'agent_active' || error?.message === 'agent_active') { openTakeover(); return; }
        // Cancellation reconciles noVNC with the latest confirmed control state. A newer owner/Stop
        // status remains authoritative even if an older gesture's acknowledgement failed or timed out.
        banner('Control was not confirmed. That gesture was dropped; try again when the viewer is connected.');
    } });

// The desktop and the status stream start here, before every optional part of the page (the panel, the shell,
// presence and the listener groups below): none of it can keep them from starting (#334). Their synchronous
// start uses only the state above and firstInput; the panel, shell and presence they call into are reached
// only from their socket and timer callbacks, after this module has run.
setControl(false);
setInterval(renderCountdown, 1000);
events((doc) => {
    if (!render(doc) && doc.waits) { renderWaits(doc.waits); }
    panel.event(doc.type);
    // The shell also renders control status; pass it the current status with this message's waits.
    shell.update({ ...doc, status: lastStatus, owner_has_control: control && !checkingControl });
},
    (open, opened) => {
        if (!open && opened === false) { probeSession(); }         // closed without ever opening: a stale session?
        else if (open || lastStatus === null) { refresh(); }
    }, { stopped: () => sessionGone });
connect();

// The optional parts: each one that fails is shown and reported, and the page goes on with a stub (#334).
const panel = optional('the Password Manager panel', () => startPanel(viewerRoot), { event() {}, refresh() {} });
// The shell's status area reads this page's own status stream (below), not a second one.
const shell = optional('the app shell', () => startShell({ scope: viewerRoot,
    onPending: () => { if (currentDrawer === 'passwords') { return passwordManager?.refresh(); } },
    onBadge: (counts) => { pendingProposals = counts.proposals; pendingWaits = counts.waits; renderPasswordBadge(); } }),
    { update() {} });
const presence = optional('presence', () => startPresence((ready) => {
    if (!ready) { cancelNativeTouch(); }        // release an owned button while the old guard can still admit it
    presenceReady = ready;
    if (!ready) {
        cancelWatchPan();
        needsConfirmation = true; firstInput.cancel(); setControl(false);
    }
    else { queueMicrotask(refresh); }
}, () => firstInput.cancel(), { active: () => viewerActive,
    inputScope: { screen, keyboard: kbdInput, keyboardBar: $('kbd-bar') }, onChange: (focused) => {
    if (focused) {
        // Confirm a possible missed hand-back before admitting new input. Keep held keys and
        // modifier latches until authoritative status says control changed; focus alone cannot release them.
        checkingControl = true;
        if (kitPage) { paintState('loading'); }
        else if ($('control-state')) { $('control-state').className = 'badge outline neutral'; }
        if ($('control-state-label')) { $('control-state-label').textContent = 'Checking control…'; }
        renderCountdown();
        refresh();
    }
    else { cancelWatchPan(); cancelNativeTouch(); firstInput.cancel(); releaseMouse(); endPaste(); }
} }), { report() {}, input: async () => { throw new Error('presence did not start'); }, focused: () => false,
    screenInput() {}, scopeChanged() {}, cancelIdle: async () => ({}), pause() {}, resume() {} });

// ---------- the session ----------

// A /ws socket that closed without ever opening may have met a 403: a browser does not show a WebSocket's refusal to
// the page, so one plain request (one per failed attempt, on the reconnect backoff) asks whether the session still
// exists. Anything but a 403 keeps today's retries.
async function probeSession() {
    if (probing || sessionGone) { return; }
    probing = true;
    try {
        await api('GET', '/api/status');
        if (lastStatus === null) { refresh(); }                  // the session is fine: today's first status read
    } catch (e) {
        if (e?.status === 403 || e?.code === 'forbidden') { sessionExpired(); }
    } finally {
        probing = false;
    }
}

// The session is gone: reload once with the marker, which gives the page a new session; a page that already did so
// stops retrying and says so, with a Reload that drops the marker.
function sessionExpired() {
    if (sessionGone) { return; }
    sessionGone = true;
    clearTimeout(retryTimer);
    if (!reauthed && viewerRoot.isConnected !== false) {
        location.replace(location.pathname + location.search + '#om-reauth');
        return;
    }
    hideConnectionChip();
    const reload = el('button', { class: kitPage ? 'btn' : 'button', text: 'Reload',
        onclick: () => location.replace(location.pathname + location.search) });
    if (kitPage) {
        $('desktop-startup-status').hidden = true;
        screenMsg.replaceChildren(el('b', { text: 'Session expired' }), reload);
    }
    else { screenMsg.textContent = 'Session expired - Reload'; screenMsg.append(reload); }
    screenMsg.hidden = false;
    $('conn-state').textContent = 'disconnected';
}

// ---------- the desktop ----------

function updateConnectionChipVisibility() {
    if (kitPage) { return; }
    const chip = $('connection-chip');
    if (!chip) { return; }
    chip.hidden = !chip.dataset.state || !viewerActive;
}

function hideConnectionChip() {
    if (kitPage || !$('connection-chip')) { return; }
    delete $('connection-chip').dataset.state;
    updateConnectionChipVisibility();
}

function showConnectionMessage(message, label, offline = false) {
    if (kitPage) {
        window.CESite.setStatus(screen, { subject: 'globe', status: 'Desktop · ' + label.toLowerCase(),
            tone: offline ? 'danger' : 'ok', live: offline ? 'stale' : 'busy' });
        const detail = screenMsg.querySelector('[data-msg-detail]');
        if (detail) { detail.textContent = offline ? 'It retries by itself.' : 'Nothing to do; it opens by itself.'; }
        screenMsg.hidden = false;
        return;
    }
    const chip = $('connection-chip');
    screenMsg.textContent = message;
    screenMsg.hidden = false;
    if (!chip) { return; }
    chip.dataset.state = offline ? 'offline' : 'connecting';
    chip.className = 'badge outline danger';
    const svg = viewerRoot.querySelector('#connection-chip svg');
    if (svg) {
        svg.setAttribute('viewBox', '0 0 16 16');
        svg.setAttribute('fill', 'none');
        svg.setAttribute('stroke', 'currentColor');
        svg.setAttribute('stroke-width', '1.5');
        svg.setAttribute('stroke-linecap', 'round');
        const path = document.createElementNS(svg.namespaceURI, 'path');
        path.setAttribute('d', offline ? 'M2 6.5a8.5 8.5 0 0 1 12 0 M4.3 9a5.2 5.2 0 0 1 7.4 0 M8 11.8v.2 M3 2.5l10 11'
            : 'M8 2.5a5.5 5.5 0 1 1-5.5 5.5');
        svg.replaceChildren(path);
        chip.querySelector('span').textContent = label;
    }
    nameButton(chip, message.replace(/…$/, ''));
    updateConnectionChipVisibility();
}

function connect({ manual = false } = {}) {
    if (sessionGone) { return; }
    desktopConnected = false;
    cancelWatchPan();
    cancelNativeTouch();
    firstInput.cancel();
    clearTimeout(retryTimer);
    endPaste();                                 // a pending paste belongs to the connection it began on
    if (rfb) {
        const old = rfb;
        rfb = null;
        try { old.disconnect(); } catch (e) { /* already gone */ }
    }
    if (manual && kitPage && lastStatus === null) {
        $('desktop-startup-status').textContent = 'Connecting…';
    }
    showConnectionMessage('Connecting to the desktop…', 'Connecting');
    $('conn-state').textContent = 'connecting';
    const url = (location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/ws/vnc';
    const r = new RFB(screen, url, { shared: true });
    let opened = false;
    rfb = r;
    firstInput.attach(r);
    r.viewOnly = !control;
    applyViewMode();
    r.resizeSession = false;
    // The desktop's size (#526 slice 3): noVNC asks as soon as it may; the desktop follows the screen only once it held
    // still for RESIZE_SETTLE_MS, clamped as the proxy clamps (sendResize).
    if (r._requestRemoteResize) { r._requestRemoteResize = function () { scheduleResize(this); }; }
    r.focusOnClick = true;
    r.showDotCursor = true;
    r.background = '';                          // no colour of its own: the theme's desktop surface shows through
    // Fit never enlarges (#526): at most 100%, centred, on every screen.
    const display = r._display, autoscale = display?.autoscale;
    if (autoscale) { display.autoscale = function (...args) { autoscale.apply(this, args); if (this.scale > 1) { this.scale = 1; } }; }
    // A local zoom re-applies itself after every noVNC fit (#526 slice 4): a resize or rotation keeps the zoom and the
    // desktop point in the middle of the view.
    const updateClip = r._updateClip, updateScale = r._updateScale;
    if (updateClip && updateScale) {
        r._updateClip = function (...args) {
            if (this === rfb && localView() && this._display?.width) { keepCentre = viewCentre(); }
            return updateClip.apply(this, args);
        };
        r._updateScale = function (...args) {
            const out = updateScale.apply(this, args);
            if (this === rfb) { if (localView()) { applyZoom(); } renderZoom(); }
            return out;
        };
    }
    r.addEventListener('connect', () => {
        if (r !== rfb) { return; }
        opened = true;
        retry = 1000;
        desktopConnected = true;
        presence.resume();
        screenMsg.hidden = true;
        hideConnectionChip();
        if (kitPage) {
            const time = new Intl.DateTimeFormat('en-GB', {
                hour: '2-digit', minute: '2-digit', hourCycle: 'h23', timeZone: 'Asia/Shanghai',
            }).format(new Date());
            window.CESite.setStatus(screen, { subject: 'globe', status: 'Desktop · connected since ' + time });
            if (lastStatus === null) { $('desktop-startup-status').textContent = 'Desktop connected'; }
        }
        $('conn-state').textContent = 'connected';
        if (reconnectFocus) { reconnectFocus = false; focusScreen(); }
        refresh();
    });
    r.addEventListener('disconnect', (e) => {
        if (r !== rfb) { return; }
        rfb = null;
        desktopConnected = false;
        resetResizeTracking(false);
        firstInput.cancel();
        presence.pause();
        $('conn-state').textContent = 'disconnected';
        if (kitPage && lastStatus === null) {
            $('desktop-startup-status').textContent = e.detail.clean ? 'Desktop reconnecting' : 'Desktop not reachable';
        }
        if (e.detail.clean) { showConnectionMessage('The desktop connection ended. Reconnecting…', 'Reconnecting'); }
        else { showConnectionMessage('The desktop is not reachable. Retrying…', 'Not reachable', true); }
        if (!opened) { probeSession(); }            // closed without ever opening: a stale session?
        retryTimer = setTimeout(connect, retry);
        retry = Math.min(retry * 2, 15000);
    });
    r.addEventListener('clipboard', (e) => {
        copyToDevice(e.detail.text);
    });
    r.addEventListener('desktopname', (e) => {
        const name = e.detail.name;
        if (viewerRoot.isConnected !== false) document.title = name && name !== instanceTitle && name !== desktopName ? instanceTitle + ' · ' + name : instanceTitle;
    });
    resetResizeTracking(resizeControlWanted());
    updateResize();
}

// ---------- the desktop's size (#526 slice 3, #850) ----------
//
// Taking control, connecting or reconnecting with the same host window keeps the desktop's current size. While you
// hold control on Browser, an intentional host window resize or rotation asks the desktop for the screen's own size:
// at least 500 px wide, at most 2560x1440, the limits the proxy clamps to (om_browser_ui/rfb.py), so a clamped answer
// is never asked again. Fit then shows it at 1:1 when it fits. Watching, Stop agents and the Phone view never
// resize; the agents get 1600x1000 back from the controller when they get control. A resize or rotation asks once the
// window held still for RESIZE_SETTLE_MS, so dragging a window does not thrash the desktop.
const DESKTOP_WIDTH = [500, 2560], DESKTOP_HEIGHT = [300, 1440];
const RESIZE_SETTLE_MS = 500;
// Whether the desktop follows the screen while a Passwords or Files panel holds part of it. Off: the page you fill
// does not reflow under the panel; one request after it closes if the host window changed meanwhile.
const RESIZE_WITH_DRAWER = false;
function hostWindowSize() {
    return { w: Math.round(window.innerWidth || 0), h: Math.round(window.innerHeight || 0) };
}
function sameHostSize(a, b) { return Boolean(a && b && a.w === b.w && a.h === b.h); }
function resizeControlWanted() {
    return viewerActive && control && lastStatus?.control?.mode !== 'stopped';
}
function resizeWanted() {
    return resizeControlWanted() && (RESIZE_WITH_DRAWER || !currentDrawer);
}
function desktopSizeFor(size) {
    const clamp = (value, [low, high]) => Math.min(Math.max(Math.floor(value), low), high);
    return { w: clamp(size.w, DESKTOP_WIDTH), h: clamp(size.h, DESKTOP_HEIGHT) };
}
function resetResizeTracking(eligible) {
    clearTimeout(resizeTimer);
    resizeTimer = null;
    hostResizePending = false;
    resizeHostSize = eligible ? hostWindowSize() : null;
}
function updateResize() {
    const eligible = resizeControlWanted();
    if (!eligible) {
        resetResizeTracking(false);
        if (rfb) { rfb.resizeSession = false; }
        return;
    }
    if (!resizeHostSize) { resizeHostSize = hostWindowSize(); }
    if (!rfb) { return; }
    const want = resizeWanted();
    if (want === rfb.resizeSession) { return; }
    clearTimeout(resizeTimer);
    resizeTimer = null;
    // A request the proxy dropped when control ended was never answered: a new control period may ask again.
    if (want) { rfb._pendingRemoteResize = false; }
    rfb.resizeSession = want;
}
function noteHostResize() {
    if (!resizeControlWanted()) { return; }
    const now = hostWindowSize();
    if (!resizeHostSize) { resizeHostSize = now; return; }
    hostResizePending = !sameHostSize(now, resizeHostSize);
    if (!hostResizePending) { clearTimeout(resizeTimer); resizeTimer = null; return; }
    if (rfb && resizeWanted()) { scheduleResize(rfb); }
}
function scheduleResize(r) {
    clearTimeout(resizeTimer);
    resizeTimer = null;
    if (r !== rfb || !r.resizeSession || !hostResizePending || !resizeWanted()) { return; }
    resizeTimer = setTimeout(() => sendResize(r), RESIZE_SETTLE_MS);
}
function sendResize(r) {
    resizeTimer = null;
    if (r !== rfb || !r.resizeSession || !resizeWanted() || !hostResizePending || r._viewOnly
        || !r._supportsSetDesktopSize || r._pendingRemoteResize) { return; }
    const box = r._screen?.getBoundingClientRect?.();
    if (!box) { return; }                       // no screen laid out yet: nothing to measure
    const size = desktopSizeFor({ w: box.width, h: box.height });
    resizeHostSize = hostWindowSize();
    hostResizePending = false;
    if (size.w === r._fbWidth && size.h === r._fbHeight) { return; }
    r._pendingRemoteResize = true;
    r._lastResize = Date.now();
    RFB.messages.setDesktopSize(r._sock, size.w, size.h, r._screenID, r._screenFlags);
}

// Fit scales the desktop. Watch gestures pan a clipped viewport in Actual size or when zoomed.
function applyViewMode(place) {
    if (!rfb) { renderZoom(); return; }
    const local = localView();
    const scale = fit && !local, clip = !fit || local;
    // Reassigning the same noVNC mode can replace the local crop with native dimensions before
    // applyZoom reads its centre. Native Fit and Actual still refresh sizing on control changes.
    if (!local || rfb.scaleViewport !== scale) { rfb.scaleViewport = scale; }
    if (!local || rfb.clipViewport !== clip) { rfb.clipViewport = clip; }
    rfb.dragViewport = false;
    if (local) { applyZoom(place); }
    watchPanEnabled = (!fit || local) && !control;
    // Only a pan press: a status render calls this, and a held tap offer outlives renders (review a10 R1).
    if (!watchPanEnabled) { cancelPanPress(); }
    renderZoom();
}

// ---------- local zoom ----------
function localView() { return zoom !== 1 || pinching; }
function viewCentre() {
    const vp = rfb._display._viewportLoc;
    return { x: vp.x + vp.w / 2, y: vp.y + vp.h / 2 };
}
// The base view: Fit never enlarges (min(100%, the width that fits, the height that fits)); Actual size is 100%.
function bothScale(d, size) { return fit ? Math.min(1, size.w / d.width, size.h / d.height) : 1; }
// Size the clipped viewport at the zoomed scale. The optional placement is a
// desktop point to keep under a client point ({x, y, cx, cy}), or nothing (keep the middle of the view).
function applyZoom(place) {
    const r = rfb, d = r?._display;
    const centre = keepCentre;
    keepCentre = null;
    if (!d?.width || !d.height) { return; }
    const size = r._screenSize();
    if (!size.w || !size.h) { return; }
    const vp = d._viewportLoc;
    const middle = centre || viewCentre();
    const s = bothScale(d, size) * Math.min(ZOOM_MAX, zoom);
    d.viewportChangeSize(Math.min(d.width, size.w / s), Math.min(d.height, size.h / s));
    d.scale = s;
    r._setClippingViewport(vp.w < d.width || vp.h < d.height);
    let x, y;
    if (place) {
        const box = r._canvas.getBoundingClientRect();
        x = place.x - (place.cx - box.left) / s;
        y = place.y - (place.cy - box.top) / s;
    } else {
        x = middle.x - vp.w / 2;
        y = middle.y - vp.h / 2;
    }
    d.viewportChangePos(Math.round(x) - vp.x, Math.round(y) - vp.y);
}
function resetZoom() {
    zoom = 1;
    applyViewMode();
}
function renderZoom() {
    const d = rfb?._display, size = rfb?._screen ? rfb._screenSize() : null;   // no screen yet: nothing to measure
    const ready = Boolean(d?.width && d.height && size?.w && size.h);
    const local = zoom !== 1;
    const chip = $('zoom-chip');
    if (chip) {
        const percent = Math.round(zoom * 100) + '%';
        chip.hidden = !kitPage && !local;
        chip.textContent = kitPage ? percent : percent + ' ×';
        nameButton(chip, 'Zoom ' + percent + ', back to 100%');
    }
    if (kitPage) { $('browser-size').textContent = ready ? d.width + ' × ' + d.height : ''; }
}
function doubleTapActs() { return zoom !== 1; }
// A held offer ends for real reasons only (a new touch, a second tap, a gesture, a control or epoch change, blur, a
// hidden page, presence, a drawer, a reconnect), and takes the first input it holds with it.
function cancelOffer() {
    const offer = pendingOffer;
    if (offer === null) { return; }
    pendingOffer = null;
    clearTimeout(offer.timer);
    if (offer.attempt && firstInput.pending === offer.attempt) { firstInput.cancel(); }
}
// Watching on touch, a tap offers control. When a double-tap would do something here, the offer waits a moment for a
// second tap, which cancels it; drags, pinches and long presses never offer control.
function offerAfterTap(run, attempt = null) {
    cancelOffer();
    if (touchTap?.double) {                     // the second tap of a double-tap offers nothing
        if (attempt && firstInput.pending === attempt) { firstInput.cancel(); }
        return;
    }
    if (!touchTap || !doubleTapActs()) { run(); return; }
    const offer = { attempt, timer: setTimeout(() => { if (pendingOffer === offer) { pendingOffer = null; run(); } }, DOUBLE_TAP_WAIT_MS) };
    pendingOffer = offer;
}

function setControl(has, keepKeyboard = false) {
    if (!has && control) { releaseHeld(); }     // while it still can: a view-only noVNC sends nothing
    if (has !== control) {
        cancelOffer();                          // a real control change ends a held tap offer and its attempt
        cancelNativeTouch();
        endPaste();                             // a paste belongs to the control period it began in
        if (has) { controlPeriod++; }
    }
    control = has;
    if (rfb) { rfb.viewOnly = !has && !firstInput.pending; }
    applyViewMode();
    if ($('kbd-toggle')) { $('kbd-toggle').disabled = !has; }
    if ($('kbd-button')) { $('kbd-button').disabled = !has; }
    $('viewer-bar').dataset.control = has ? 'owner' : 'watch';
    // The mode frame (#526): neutral while viewing, warning/you while taps and keys reach the desktop.
    if (kitPage) { $('viewer-frame').dataset.tone = has ? 'you' : 'watch'; }
    else if ($('viewer-frame')) { $('viewer-frame').className = has ? 'badge outline warning viewer-frame' : 'badge outline neutral viewer-frame'; }
    if (!has && !firstInput.pending) {
        if (!keepKeyboard) { hideKeyboard(); }
        releaseModifiers();
    }
    updateResize();
}

function confirmInputEpoch(epoch) {
    if (typeof epoch === 'number' && epoch > inputEpoch) {
        cancelWatchPan();
        cancelNativeTouch();
        releaseHeld();
        endPaste();
        controlPeriod++;
        inputEpoch = epoch;
    }
}

// ---------- status ----------
//
// The controller's status (om_browser_ctl: Controller.status): control {mode, epoch, epoch_reason, mode_since,
// mode_by, lease {principal, label, purpose, since}, credential_flow}, engine {state, detail, blocking_pages},
// browser {version, pages, open_dialogs}, key_store {backend, detail}, auth_waits [...], downloads {tracked,
// in_progress} and, when the engine is blocked, attention. Mode `agents`: agents act under the lease; `owner`:
// the owner took control; `stopped`: the owner stopped every agent.

function leaseText(lease) {
    if (!lease) { return null; }
    const who = readableWho(lease);
    return who + (lease.since ? ' since ' + when(lease.since) : '');
}

function blockingText(status) {
    const pages = pick(status, 'engine.blocking_pages') || [];
    const dialogs = pick(status, 'browser.open_dialogs') || [];
    const names = pages.map((p) => pick(p, 'url_origin', 'title', 'target_id'))
        .concat(dialogs.map((d) => pick(d, 'type', 'target')));
    return names.length ? names.map(show).join(', ') : 'none';
}

function render(doc, fromRefresh = false, surfaceFeedback = true) {
    const status = doc.status || {};
    const epoch = pick(status, 'control.epoch');
    // Epoch fences ownership across every transport and the first-input ACK. Samples also order
    // status changes within an epoch (Hold, readiness, presence), including delayed HTTP replies.
    if (typeof epoch === 'number' && epoch < Math.max(statusEpoch, firstInput.epoch)) { return false; }
    const newerEpoch = typeof epoch === 'number' && epoch > statusEpoch;
    if (!newerEpoch && typeof doc.status_sample === 'number' && doc.status_sample < statusSample) { return false; }
    confirmInputEpoch(epoch);
    // Controller start advances the persisted epoch. A reboot can reset the monotonic sample clock.
    if (newerEpoch) { statusSample = -Infinity; }
    statusEpoch = Math.max(statusEpoch, epoch || 0);
    if (typeof doc.status_sample === 'number') { statusSample = doc.status_sample; }
    statusGeneration++;
    checkingControl = false;
    lastStatus = status;
    firstInput.status(Boolean(doc.owner_has_control) && !needsConfirmation, pick(status, 'control.epoch'), pick(status, 'control.resuming'),
        pick(status, 'control.mode'), fromRefresh);
    setControl(Boolean(doc.owner_has_control) && presenceReady && !needsConfirmation,
        fromRefresh && document.activeElement === kbdInput && presence.focused());
    const ctl = status.control || {};
    const mode = ctl.mode;
    const p = ctl.presence || {};
    countdown = { presence: p, at: performance.now() };
    const lease = leaseText(ctl.lease);
    const flow = ctl.credential_flow;
    // The state pill is an outline in its tone, as the design of record draws it (#526).
    if (kitPage) {
        paintState(mode === 'stopped' ? 'danger' : control ? 'ok' : mode === 'owner' ? 'loading' : ctl.activity ? 'working' : 'neutral');
    } else {
        $('control-state').className = 'badge outline ' + (mode === 'stopped' ? 'danger' : control ? 'warning' : 'info');
        $('control-state-icon').setAttribute('href', mode === 'stopped' ? '#viewer-icon-stop'
            : control ? '#viewer-icon-hand' : '#viewer-icon-coordinator');
    }
    const pill = $('control-state-label');
    if (pill) {
        const pauseSummary = typeof status?.pause?.summary === 'string' && status.pause.summary ? status.pause.summary : '';
        pill.textContent = mode === 'stopped' ? (pauseSummary ? 'Agents stopped · ' + pauseSummary
            : control ? 'Agents stopped · you have control' : 'Agents stopped')
            : control ? (p.held ? 'You have control · held' : 'You have control · presence')
                : mode === 'owner' ? (ctl.resuming ? 'Resuming agents…' : 'Confirming owner control…')
                : kitPage && ctl.activity ? 'Agent in control · ' + readableWho(ctl.activity)      // the design's words (v3.2.2)
                : AGENTS_CONTROL + (ctl.activity ? ''
                    : flow ? ' · Signing in for ' + readableWho(flow) : lease ? ' · ' + readableWho(ctl.lease) : '');
        if (kitPage && mode === 'agents' && readableWho(ctl.activity) === 'Scout') {
            const { CEUI, CESite } = window;
            pill.replaceChildren('Agent in control · ', CESite.nodes(CEUI.rm('⌕')), ' Scout');
        }
    }
    syncTakeoverButton(ctl);
    $('resume').disabled = mode === 'agents';
    $('stop').disabled = mode === 'stopped';
    if ($('takeover-stop')) { $('takeover-stop').disabled = $('stop').disabled; }
    $('hold').disabled = mode !== 'owner' || Boolean(ctl.resuming);
    $('hold').setAttribute('aria-pressed', String(Boolean(p.held)));
    $('hold-label').textContent = p.held ? 'Unpin control' : 'Hold control';
    // One of Take control and Resume agents shows (#526); Resume whenever agents are stopped.
    const primary = mode === 'stopped' || (control && !watchOnly) ? 'resume' : 'take';
    $('viewer-bar').dataset.primary = primary;
    if (kitPage) {
        const button = $(primary === 'resume' ? 'resume' : 'takeover');
        if (!button.contains($('control-state'))) { button.append($('control-state')); }
        $('desktop-startup-status').hidden = true;
        $('takeover').hidden = false;
        $('browser-topbar').dataset.primary = primary;
        $('browser-topbar').querySelector('.utb-status').removeAttribute('aria-hidden');
        window.CESite.setStopped(screen, mode === 'stopped');
    }
    $('hold-menu').disabled = $('hold').disabled;
    $('hold-menu').setAttribute('aria-pressed', String(Boolean(p.held)));
    $('hold-menu-label').textContent = $('hold-label').textContent;
    const task = pick(ctl, 'lease.purpose');
    renderActivity(ctl);
    renderRequests(ctl.requests || []);
    $('takeover-label').textContent = watchOnly ? 'Take over' : 'Take control';
    if (surfaceFeedback) {
        if (takeoverOpen) { renderTakeover(); }
        if (status.attention) {
            banner(String(status.attention));
            attentionShown = true;
        } else if (attentionShown) {
            banner('');
            attentionShown = false;
        }
    }

    const waits = Array.isArray(status.auth_waits) ? status.auth_waits : [];
    const pending = waits.filter((w) => w.state === 'pending').length;
    const downloads = status.downloads || {};
    const modeText = { agents: 'agents', owner: 'owner', stopped: 'agents stopped' }[mode] || show(mode);
    const rows = [
        ['Control', (control ? 'you' : lease || 'free') + ' · mode ' + modeText
            + (ctl.mode_since ? ' since ' + when(ctl.mode_since) : '') + (ctl.mode_by ? ' by ' + show(ctl.mode_by) : '')],
        ['Epoch', ctl.epoch !== undefined ? ctl.epoch + (ctl.epoch_reason ? ' (' + ctl.epoch_reason + ')' : '') : undefined],
        ['Task', task],
        ['Owner presence', (p.focused || 0) + ' focused, ' + (p.visible || 0) + ' visible, ' + (p.viewers || 0) + ' connected'],
        ['Automatic resume', p.state],
        ['Last release', p.last_reason],
        ['Engine', [pick(status, 'engine.state'), pick(status, 'engine.detail')].filter(Boolean).map(show).join(': ')],
        ['Browser', [pick(status, 'browser.version'), pick(status, 'browser.pages') !== undefined
            ? status.browser.pages + ' pages' : null].filter(Boolean).join(' · ')],
        ['Key store', pick(status, 'key_store.backend')],
        ['Blocking dialogs', blockingText(status)],
        ['Attention', status.attention || 'none'],
        ['Sign-in waits', pending + ' pending' + (waits.length > pending ? ', ' + (waits.length - pending) + ' ended' : '')],
        ['Downloads', (downloads.in_progress || 0) + ' in progress, ' + (downloads.tracked || 0) + ' since the controller started'],
    ];
    const list = clear($('status-list'));
    const ids = { Epoch: ctl.epoch !== undefined ? String(ctl.epoch) : null, Control: ctl.mode_by ? show(ctl.mode_by) : null };
    for (const [name, value] of rows) {
        const detail = el('dd', { text: show(value) });
        if (ids[name] && detail.textContent.includes(ids[name])) {
            const [before, ...after] = detail.textContent.split(ids[name]);
            detail.textContent = before;
            detail.append(copyCode(ids[name], kitPage ? { class: 'btn ghost sm' } : undefined), after.join(ids[name]));
        }
        if (name === 'Automatic resume') { resumeDetail = detail; }
        list.append(el('dt', { text: name }), detail);
    }
    renderCountdown();
    $('status-raw').textContent = JSON.stringify(status, null, 2);
    if (doc.waits) { renderWaits(doc.waits); }
    return true;
}

function renderCountdown() {
    if (!countdown) { return; }
    const p = countdown.presence;
    const { remaining, text } = controlCountdown(p, performance.now() - countdown.at);
    const warning = p.idle_countdown !== null && p.idle_countdown !== undefined;
    $('idle-notice').hidden = !warning;
    $('idle-countdown').textContent = 'No viewport input: agents resume in ' + remaining + 's.';
    const releasing = Boolean(control && text);
    const releaseNotice = $('release-notice');
    if (releaseNotice) {
        releaseNotice.hidden = !releasing;
        $('release-countdown').textContent = releasing ? text : '';
    }
    const mode = pick(lastStatus || {}, 'control.mode');
    const pill = $('control-state-label');
    if (watchOnly) { pill.textContent = 'Watching'; }
    else if (deferredRequest) {
        const seconds = Math.max(0, Math.ceil(deferredRequest.seconds - (performance.now() - deferredRequest.at) / 1000));
        pill.textContent = 'Agents resume in ' + seconds + ' s for ' + deferredRequest.who;
    } else if (!checkingControl && control) {
        pill.textContent = mode === 'stopped' ? 'Agents stopped · you have control'
            : p.held ? 'You have control · held' : 'You have control · presence';
        if (remaining !== null && (warning || releasing)) { pill.textContent += ' · ' + remaining + ' s'; }
    }
    // The phone pill (#526): one word and the same ticking seconds.
    const working = !control && mode === 'agents' && pick(lastStatus || {}, 'control.activity') && (kitPage || !phoneLayout?.matches);
    $('control-state-word').textContent = deferredRequest ? 'Resuming' : mode === 'stopped' ? 'Stopped' : control ? 'You control'
        : mode === 'owner' && !watchOnly ? 'Confirming' : mode ? (working ? (kitPage ? 'agent in control' : 'Viewing · agents working') : 'Viewing') : 'Connecting';
    const seconds = pill.textContent.match(/ (\d+) s(?: for |$)/);
    $('control-state-count').textContent = seconds ? seconds[1] + ' s' : '';
    // The control toggle (#526 v13) shows the state in a word and does the next step; its ▾ follows its tone.
    const stopped = mode === 'stopped' && !deferredRequest;
    const tone = stopped ? 'danger' : $('viewer-bar').dataset.primary === 'resume' ? 'warning' : 'info';
    const face = $('resume-face');
    if (face) {
        face.className = 'badge outline ' + (stopped ? 'danger' : 'warning') + ' toggle-face';
        $('resume-icon').setAttribute('href', stopped ? '#viewer-icon-stop' : '#viewer-icon-hand');
        const word = stopped ? 'Stopped' : 'You';
        const time = !stopped && seconds ? seconds[1] + ' s' : '';
        $('resume-word').textContent = word;
        $('toggle-time').textContent = time;
        const next = stopped ? 'Resume agents' : 'Give back to the agents';
        nameButton($('resume'), [word, time].filter(Boolean).join(' ') + ': ' + next);
        const take = $('takeover-label').textContent;
        const activity = $('agent-activity').textContent.replace(/^Agent working:/, 'An agent is working:');
        const waiting = lastStatus?.control?.waiting?.length || 0;
        const wait = waiting ? ' ' + waiting + (waiting === 1 ? ' agent' : ' agents') + ' waiting.' : '';
        nameButton($('takeover'), 'Agents: ' + take + '. ' + activity + '.' + wait);
        $('control-more-face').className = 'badge outline ' + tone + ' toggle-face';
    } else if (kitPage) {
        nameButton($('takeover'), $('takeover-label').textContent);     // Take control, or Take over after Watch only
    }
    if (resumeDetail) {
        // Routine activity can extend the idle deadline on another viewer. Show idle seconds only during
        // the warning, whose start/cancellation is a controller transition; absence deadlines are fixed.
        resumeDetail.textContent = remaining === null ? show(p.state)
            : p.release_reason === 'idle' && !warning ? 'idle; warning in the last 30s without viewport activity'
                : p.release_reason + ' in ' + remaining + 's' + (p.password_grace ? ' (password grace)' : '');
    }
    // The visible chip and toast seconds are non-live. Announce only a change of state,
    // retaining the locally ticking countdown for sighted readers without a per-second interruption.
    const spoken = deferredRequest ? 'Agents resume shortly for ' + deferredRequest.who
        : (pill?.textContent || '').replace(/ · \d+ s$/, '') + (releasing ? ' · releasing control'
            : warning && control ? ' · idle warning: agents resume soon' : '');
    if ($('control-announcement').textContent !== spoken) { $('control-announcement').textContent = spoken; }
}

async function refresh() {
    const request = ++refreshGeneration;
    const started = statusGeneration;
    try {
        const doc = await api('GET', '/api/status');
        if (request !== refreshGeneration || (doc.status_sample === undefined && started !== statusGeneration) ||
            !render(doc, true)) { return; }
        shell.update(doc);
        const rendered = statusGeneration;
        const waits = (await api('GET', '/api/auth/waits')).waits;
        if (request !== refreshGeneration || rendered !== statusGeneration) { return; }
        renderWaits(waits);
        shell.update(Object.assign({}, doc, { waits }));
    } catch (e) {
        if (e.code !== 'forbidden') { banner('Status is not available (' + e.code + ').'); }
    }
}

// ---------- sign-in waits ----------

function renderWaits(waits) {
    const list = Array.isArray(waits) ? waits : [];
    const active = list.filter((w) => (w.state || 'pending') === 'pending');
    pendingWaits = active.length;
    renderPasswordBadge();
    const link = $('pw-needs-waits');
    if (!link || !link.querySelector) { return; }
    if (!kitPage) { link.className = pendingWaits ? 'alert warning pm-count-link' : 'card pm-count-link'; }
    const count = link.querySelector('.pm-count-badge');
    if (count) {
        count.textContent = String(pendingWaits);
        count.className = kitPage ? 'badge pm-count-badge' + (pendingWaits ? ' count' : '')
            : pendingWaits ? 'badge warning pm-count-badge' : 'badge outline neutral pm-count-badge';
    }
    const sub = link.querySelector('.pm-count-sub');
    if (sub) {
        if (pendingWaits) {
            const parts = active.slice(0, 3).map((w) => [pick(w, 'service_label') || pick(w, 'account_label'),
                pick(w, 'kind') === 'code' ? 'code' : pick(w, 'kind') === 'approval' ? 'approval' : show(pick(w, 'kind'))]
                .filter(Boolean).join(' '));
            sub.textContent = (parts.length ? parts.join(' · ') + ' · ' : '') + '1 click each';
            sub.hidden = false;
        } else {
            sub.textContent = '';
            sub.hidden = true;
        }
    }
}

// ---------- controls ----------

function controlMessage(code) {
    return {
        agent_active: 'An agent is working in OM Browser. Choose Take over to interrupt it.',
        unknown_request: 'That request no longer exists. The browser status will update.',
        not_pending: 'That request was already answered. The browser status will update.',
        invalid: 'That answer was not valid. Choose one of the request buttons again.',
        control_changed: 'Control changed before that action finished. Review the current browser status.',
        unreachable: 'The OM Browser controller is not reachable. Try again when it reconnects.',
    }[code] || 'The controller did not do that (' + code + ').';
}

function syncTakeoverButton(ctl) {
    const button = $('takeover');
    button.disabled = !watchOnly && (ctl?.mode === 'stopped' || (ctl?.mode === 'owner' && !ctl.resuming));
}

async function controlAction(action, body = {}, visit = surfaceVisit) {
    const remember = action === 'takeover' && body.confirm && Boolean($('takeover-remember')?.checked);
    const sameSurface = () => viewerActive && visit === surfaceVisit;
    try {
        // The shared API helper's automatic 403 banner would bypass the surface check.
        const doc = await request('POST', '/api/control/' + action, body, undefined, null);
        if (action === 'takeover' && takeoverAccepted(doc)) {
            needsConfirmation = false; watchOnly = false;
            if (remember) { confirmedUntil = Date.now() + 10 * 60 * 1000; }
        }
        if (render(doc, false, sameSurface())) { shell.update(doc); }
        if (sameSurface()) { banner(''); }
        return doc;
    } catch (e) {
        if (!sameSurface()) { return null; }
        if (e.code === 'agent_active') { openTakeover(); }
        else if (e.code === 'forbidden') {
            banner('This page is no longer allowed to act (the session ended or the controller restarted). Reload the page.');
        } else { banner(controlMessage(e.code)); }
        return null;
    }
}

// The controller supplies the final readable identity. Raw principals, labels and ids belong in details only.
function readableWho(actor) { return typeof actor?.who === 'string' && actor.who.trim() ? actor.who : 'an agent'; }
function agentActive() { return lastStatus?.control?.mode === 'agents' && Boolean(lastStatus.control.activity); }
function confirmationActive() { return Date.now() < confirmedUntil; }
// Mode changes before the engine's in-flight input has exited. This accepts the owner's
// confirmed decision; owner_has_control/input_ready still fences every desktop input.
function takeoverAccepted(doc) { return Boolean(doc?.owner_has_control || doc?.status?.control?.mode === 'owner'); }
function renderTakeover() {
    const activity = lastStatus?.control?.activity;
    if (kitPage) {
        const who = readableWho(activity).slice(0, 80);
        const task = typeof activity?.what === 'string' ? activity.what.slice(0, 256) : 'using the browser';
        const issue = /#\d{1,8} \([^()]*\)$/.exec(task);
        const { CEUI, CESite } = window;
        const role = who === 'Scout' ? CESite.nodes(CEUI.rm('⌕')) : null;
        $('takeover-message').replaceChildren(...(role ? [role, ' '] : []), who + ' is ',
            issue ? task.slice(0, issue.index) : task,
            ...(issue ? [CESite.nodes(CEUI.iss(issue[0]))] : []), '. Taking over pauses it.');
        return;
    }
    $('takeover-message').textContent = readableWho(activity) + ' is using the browser: ' +
        (activity?.what || 'working in OM Browser') + ' (since ' + (activity?.since ? when(activity.since) : 'just now') + ')';
}
function openTakeover() {
    if (!viewerActive) { return; }
    cancelWatchPan();
    cancelNativeTouch();
    firstInput.cancel(); cancelPointer(); endPaste();
    releaseHeld();
    resetKeyboard();
    takeoverOpen = true;
    $('viewer-bar').setAttribute('data-confirming', 'true');
    $('takeover-overlay').hidden = false;
    if ($('takeover-remember')) { $('takeover-remember').checked = false; }
    renderTakeover();
    focusScreen();
    // A code-only refusal may have arrived before the activity status; fetch its readable identity now.
    refresh();
}
function closeTakeover() {
    takeoverOpen = false;
    $('viewer-bar').setAttribute('data-confirming', 'false');
    $('takeover-overlay').hidden = true;
    focusScreen();
    renderCountdown();
    scheduleBarHide();
}
async function confirmTakeover() {
    if (!takeoverOpen || takeoverBusy) { return; }
    focusScreen();
    if (!presenceReady || !desktopConnected || !presence.focused()) {
        banner(DESKTOP_FOCUS_MESSAGE); return;
    }
    const visit = surfaceVisit;
    takeoverBusy = true;
    $('takeover-confirm').disabled = true;
    try {
        const doc = await controlAction('takeover', { confirm: true });
        if (takeoverOpen && visit === surfaceVisit && takeoverAccepted(doc)) { closeTakeover(); }
    } finally {
        takeoverBusy = false;
        $('takeover-confirm').disabled = false;
    }
}
function syncResponsiveTitles() {
    const tip = $('bar-tip');
    if (tip) { tip.hidden = true; }
    for (const id of ['kbd-button', 'more-toggle', 'passwords-open']) {
        const button = $(id);
        if (!button) { continue; }
        const label = button.getAttribute?.('aria-label') || '';
        const show = tipAddsInfo(button, label);
        if (kitPage || id === 'more-toggle') {
            button.removeAttribute?.('title');
            if (kitPage) {
                if (show) { button.dataset.tip = label; } else { delete button.dataset.tip; }
            }
        } else if (show) {
            button.title = label;
        } else {
            button.removeAttribute?.('title');
        }
    }
}
function nameButton(button, name) {
    button.setAttribute('aria-label', name);
    const show = tipAddsInfo(button, name);
    if (kitPage) {
        button.removeAttribute?.('title');
        if (show) { button.dataset.tip = name; } else { delete button.dataset.tip; }
        return;
    }
    if (show) { button.title = name; } else { button.removeAttribute?.('title'); }
    if (button.dataset?.tip !== undefined) {
        if (show) { button.dataset.tip = name; } else { delete button.dataset.tip; }
    }
}

function renderActivity(ctl) {
    const activity = ctl.mode === 'agents' && ctl.activity;
    // On the kit page the state says "Agent in control"; its menu adds who and what without saying the state again (D49).
    $('agent-activity').textContent = activity ? (kitPage ? '' : 'Agent working: ') + readableWho(activity) + ' · ' + activity.what : 'Browser free';
    if (kitPage) { $('agent-activity').removeAttribute?.('title'); }
    else { $('agent-activity').title = $('agent-activity').textContent; }   // the whole line when the bar cuts it short
    const waiting = Array.isArray(ctl.waiting) ? ctl.waiting : [];
    for (const [id, n] of [['active-count', ctl.activity ? 1 : 0], ['waiting-count', waiting.length]]) {
        const count = $(id);
        if (!count) { continue; }                  // the kit page draws no count on the toggle: the waiting list says it
        count.hidden = n === 0;
        count.textContent = n > 9 ? '9+' : String(n);
    }
    const list = clear($('agent-waiting'));
    list.hidden = waiting.length === 0;
    const lines = [];
    for (const item of waiting) {
        const text = item.place + '. ' + readableWho(item) + ' · ' + item.purpose + (item.since ? ' (since ' + when(item.since) + ')' : '');
        list.append(el('li', kitPage ? { text } : { text, title: text }));
        lines.push(text);
    }
    if (kitPage) { list.removeAttribute?.('title'); }
    else { list.title = lines.join('\n'); }                                // the whole list when the bar cuts it short
}
function renderRequests(requests) {
    const pending = requests.filter(r => r.state === 'pending');
    const deferred = requests.find(r => r.state === 'deferred');
    deferredRequest = deferred ? { who: readableWho(deferred), seconds: deferred.resume_in_s, at: performance.now() } : null;
    const root = $('control-requests');
    // Reconcile by id: a routine status push never replaces a button under the owner's pointer.
    for (const [id, card] of requestCards) {
        if (!pending.some(r => r.id === id)) { card.node.remove(); requestCards.delete(id); }
    }
    root.hidden = pending.length === 0;
    queueMicrotask(measureBar);       // the drawers' room depends on the request cards
    for (const request of pending) {
        let card = requestCards.get(request.id);
        if (!card) {
            const text = el('p', { class: kitPage ? 'wait-card-title' : 'card-meta' });
            const actions = el('div', { class: kitPage ? 'dlg-acts' : 'row' });
            card = { node: el('article', { class: kitPage ? 'wait-card' : 'card surface-overlay' }, text, actions), text, buttons: [] };
            for (const [answer, label] of [['let', 'Let it'], ['not_now', 'Not now'], ['later', 'In 1 minute']]) {
                const button = el('button', { type: 'button', class: kitPage ? 'btn sm' : 'button secondary', text: label, 'data-screen-focus': '',
                    onclick: async () => {
                        focusScreen();
                        for (const node of card.buttons) { node.disabled = true; }
                        try {
                            const doc = await api('POST', '/api/control/request', { request_id: request.id, answer });
                            render(doc); shell.update(doc);
                        } catch (e) { banner(controlMessage(e.code)); }
                        finally { for (const node of card.buttons) { node.disabled = false; } }
                    } });
                keepScreenFocus(button);
                actions.append(button); card.buttons.push(button);
            }
            root.append(card.node); requestCards.set(request.id, card);
        }
        card.text.textContent = readableWho(request) + ' wants the browser to ' + request.purpose;
    }
}
function renderPasswordBadge() {
    if (!$('passwords-badge') || !$('passwords-open')) { return; }
    const n = pendingWaits + (pendingProposals || 0);
    if (kitPage) {
        const label = n === 0 ? 'Passwords' : pendingProposals ? n + ' waiting' : n + (n === 1 ? ' sign-in' : ' sign-ins');
        $('passwords-badge').textContent = label;
        nameButton($('passwords-open'), n ? 'Passwords drawer, ' + label : label);
        return;
    }
    $('passwords-badge').hidden = !n;
    $('passwords-badge').textContent = String(n);
    nameButton($('passwords-open'), n ? 'Passwords · ' + n + ' waiting' : 'Passwords');
}

// ---------- the control layer ----------
function inViewerBar(node) {
    return $('viewer-bar').contains(node) || (kitPage && $('browser-topbar').contains(node));
}

function measureBar() {
    const bar = $('viewer-bar');
    const bottom = bar.hidden ? 0 : bar.getBoundingClientRect?.().bottom;
    if (typeof bottom === 'number') {
        const style = document.documentElement?.style;
        style?.setProperty('--viewer-bar-bottom', bottom + 'px');
        // Drawers also keep clear of a pending request card, which stays one tap above them.
        const requests = $('control-requests');
        const below = requests && !requests.hidden ? requests.getBoundingClientRect?.().bottom : 0;
        const top = Math.max(bottom, typeof below === 'number' ? below : 0);
        style?.setProperty('--viewer-top-bottom', top + 'px');
        // The phone dock and the key row take the bottom edge: the screen section ends above them (#526).
        const dock = viewerRoot.querySelector('.bar-dock');
        const height = globalThis.innerHeight || 0;
        const docked = !bar.hidden && dock && globalThis.getComputedStyle?.(dock)?.position === 'fixed';
        const dockTop = docked ? dock.getBoundingClientRect?.().top : undefined;
        style?.setProperty('--viewer-dock-height', (typeof dockTop === 'number' ? Math.max(0, height - dockTop) : 0) + 'px');
        const keys = $('kbd-bar');
        const keysTop = keys && !keys.hidden ? keys.getBoundingClientRect?.().top : undefined;
        const edge = Math.min(...[dockTop, keysTop].filter(top => typeof top === 'number'), height);
        style?.setProperty('--viewer-bottom-inset', Math.max(0, height - edge) + 'px');
    }
}
function scheduleBarHide() {
    clearTimeout(barTimer);
    if (!touchBar || barPinned() || takeoverOpen || $('viewer-bar').hidden || !$('more-menu').hidden) { return; }
    barTimer = setTimeout(() => {
        if (inViewerBar(document.activeElement)) { scheduleBarHide(); return; }
        setBarOpen(false);
    }, 4000);
}
// Phones and narrow windows always pin the bar.
const phoneLayout = globalThis.matchMedia?.('(max-width: 960px)');
function barPinned() { return !$('bar-pin') || pinnedBar || Boolean(phoneLayout?.matches); }
// On phones the activity line is read from the top of More, not the bar's one line.
function placeActivity() {
    const line = viewerRoot.querySelector('.activity-line');
    if (!line) { return; }
    if (kitPage || !$('control-pop').hidden) { $('control-pop').prepend(line); }     // the kit page reads it in the toggle's menu
    else if (phoneLayout?.matches) { $('more-menu').prepend(line); }
    else { viewerRoot.querySelector('.controls').insertBefore(line, viewerRoot.querySelector('.bar-dock')); }
}
function applyBarPin() {
    if (!$('bar-pin') || !$('bar-handle')) { return; }
    labelViewButton('bar-pin', pinnedBar, pinnedBar ? 'Unpin bar' : 'Pin bar');
    $('bar-pin').setAttribute('aria-pressed', String(barPinned()));
    $('bar-handle').hidden = barPinned();
}
function setBarOpen(open) {
    $('viewer-bar').hidden = !open;
    if (kitPage) { $('browser-topbar').hidden = !open; }
    if ($('bar-handle')) {
        $('bar-handle').setAttribute('aria-expanded', String(open));
        $('bar-handle').setAttribute('aria-label', open ? 'Hide browser controls' : 'Show browser controls');
    }
    if (!open) { closeMenu(); }
    measureBar();
    scheduleBarHide();
}
function labelViewButton(id, pressed, label) {
    const button = $(id);
    if (!button) { return; }
    button.setAttribute('aria-pressed', String(pressed));
    const words = $(id + '-label');
    if (words) { words.textContent = label; }         // the kit page's icon buttons carry their name only
    nameButton(button, label);
}
function labelScale() {
    const label = fit ? 'Actual size' : 'Fit to screen';
    $('scale-label').textContent = label;
    labelViewButton('scale-button', fit, label);
}
function setFitMode(nextFit) {
    fit = Boolean(nextFit);
    zoom = 1;
    try {
        document.cookie = VIEW_COOKIE + '=actual; Path=/; Secure; SameSite=Strict; Max-Age=' + (fit ? 0 : 31536000);
    } catch (e) { /* keep the choice for this page */ }
    labelScale();
    applyViewMode();
}
function enterFullscreen() {
    const wrap = document.documentElement || $('screen-wrap');
    if (document.fullscreenElement) { return Promise.resolve(true); }
    if (!wrap?.requestFullscreen) { return Promise.reject(new Error('Full screen unavailable')); }
    return Promise.resolve(wrap.requestFullscreen()).then(() => true);
}
function closeControlPop() {
    const pop = $('control-pop');
    if (!pop || pop.hidden) { return; }
    pop.hidden = true;
    placeActivity();
    $('control-more').setAttribute('aria-expanded', 'false');
}
function closeMenu() { $('more-menu').hidden = true; $('more-toggle').setAttribute('aria-expanded', 'false'); scheduleBarHide(); }
function isMoreNode(node) {
    if (!node) { return false; }
    if (typeof Node !== 'undefined' && !(node instanceof Node)) { return false; }
    const menu = $('more-menu');
    const toggle = $('more-toggle');
    return Boolean(
        (menu && typeof menu.contains === 'function' && menu.contains(node))
        || node === toggle
        || (toggle && typeof toggle.contains === 'function' && toggle.contains(node))
    );
}
function moreMenuItems() {
    const menu = $('more-menu');
    if (!menu || menu.hidden || typeof menu.querySelectorAll !== 'function') { return []; }
    return [...menu.querySelectorAll('button:not(:disabled):not([hidden]), a[href]:not([hidden])')].filter((el) => {
        if (el.hidden || el.disabled) { return false; }
        if (typeof el.closest === 'function' && el.closest('[hidden]')) { return false; }
        if (typeof globalThis.getComputedStyle === 'function' && typeof Element !== 'undefined' && el instanceof Element) {
            const style = globalThis.getComputedStyle(el);
            if (style.display === 'none' || style.visibility === 'hidden') { return false; }
        }
        return true;
    });
}
function scrollMoreItemIntoView(item, items = null) {
    const menu = $('more-menu');
    if (!menu || !item || typeof menu.getBoundingClientRect !== 'function' || typeof item.getBoundingClientRect !== 'function') { return; }
    if (menu.scrollHeight <= menu.clientHeight) { return; }
    const menuRect = menu.getBoundingClientRect();
    const itemRect = item.getBoundingClientRect();
    if (!menuRect.height || !itemRect.height) { return; }
    const computed = typeof globalThis.getComputedStyle === 'function' ? globalThis.getComputedStyle(menu) : null;
    const borderTop = parseFloat(computed?.borderTopWidth) || 0;
    const borderBottom = parseFloat(computed?.borderBottomWidth) || 0;
    const paddingTop = parseFloat(computed?.paddingTop) || 0;
    const paddingBottom = parseFloat(computed?.paddingBottom) || 0;
    const viewTop = menuRect.top + borderTop + paddingTop;
    const viewBottom = menuRect.bottom - borderBottom - paddingBottom;
    const maxScroll = Math.max(0, menu.scrollHeight - menu.clientHeight);
    if (itemRect.top < viewTop) {
        const list = items || moreMenuItems();
        const atZeroBottom = itemRect.bottom - (menuRect.top + borderTop) + menu.scrollTop;
        if (item === list[0] && atZeroBottom <= menu.clientHeight - paddingBottom) {
            menu.scrollTop = 0;
        } else {
            menu.scrollTop = Math.max(0, Math.min(maxScroll, Math.floor(menu.scrollTop - (viewTop - itemRect.top))));
        }
    } else if (itemRect.bottom > viewBottom) {
        menu.scrollTop = Math.max(0, Math.min(maxScroll, Math.ceil(menu.scrollTop + (itemRect.bottom - viewBottom))));
    }
}
function focusMoreItem(item, items = null) {
    if (!item) { return; }
    item.focus?.({ preventScroll: true });
    scrollMoreItemIntoView(item, items);
}

// The name of an icon button follows a mouse pointer, 12px off and flipped at the screen edges (#526 cross-UI rule).
function followTip(button) {
    if (kitPage) { return; }
    const tip = $('bar-tip');
    if (!tip) { return; }
    const move = (e) => {
        if (e.pointerType !== 'mouse') { return; }
        const text = button.dataset?.tip || button.getAttribute('aria-label') || '';
        if (!tipAddsInfo(button, text)) { tip.hidden = true; return; }
        tip.textContent = text;
        tip.hidden = false;
        const box = tip.getBoundingClientRect?.() || { width: 0, height: 0 };
        const x = e.clientX + 12 + box.width > innerWidth ? e.clientX - 12 - box.width : e.clientX + 12;
        const y = e.clientY + 12 + box.height > innerHeight ? e.clientY - 12 - box.height : e.clientY + 12;
        document.documentElement?.style?.setProperty('--viewer-tip-x', Math.max(0, x) + 'px');
        document.documentElement?.style?.setProperty('--viewer-tip-y', Math.max(0, y) + 'px');
    };
    button.addEventListener('pointermove', move);
    button.addEventListener('pointerenter', move);
    for (const type of ['pointerleave', 'pointerdown', 'blur']) { button.addEventListener(type, () => { tip.hidden = true; }); }
}
function labelOnTouchHold(button) {
    let press;
    function clearPress() {
        clearTimeout(press?.timer);
        press = null;
        button.removeAttribute('data-label-visible');
    }
    button.addEventListener('pointerdown', (e) => {
        clearPress();
        if (e.pointerType !== 'touch') { return; }
        press = { id: e.pointerId, x: e.clientX, y: e.clientY, skipClick: false, timer: setTimeout(() => {
            press.skipClick = true;
            button.setAttribute('data-label-visible', '');
        }, 450) };
    });
    button.addEventListener('pointermove', (e) => {
        if (press?.id === e.pointerId && Math.hypot(e.clientX - press.x, e.clientY - press.y) > 8) {
            clearTimeout(press.timer);
            press.skipClick = true;
            button.removeAttribute('data-label-visible');
        }
    });
    button.addEventListener('pointercancel', clearPress);
    button.addEventListener('pointerup', (e) => {
        if (press?.id !== e.pointerId) { return; }
        clearTimeout(press.timer);
        button.removeAttribute('data-label-visible');
        if (!press.skipClick) { press = null; }
    });
    button.addEventListener('contextmenu', (e) => { if (press) { e.preventDefault(); } });
    button.addEventListener('click', (e) => {
        if (press?.skipClick && e.detail !== 0 && (!e.pointerType || e.pointerId === press.id)) {
            e.preventDefault(); e.stopImmediatePropagation(); clearPress();
        }
    }, true);
}
function usesDrawerHistory(name) {
    return kitPage && (name === 'files' || name === 'passwords');
}

function closeDrawer({ restore = false } = {}) {
    if (!currentDrawer) { return; }
    if (!restore && usesDrawerHistory(currentDrawer) && history.state?.ceBrowserDrawer === currentDrawer) {
        history.back();
    }
    if (currentDrawer === 'passwords') { passwordManager?.suspend(); }
    const panelEl = $(currentDrawer + '-drawer');
    if (panelEl) {
        panelEl.hidden = true;
        panelEl.setAttribute('aria-owns', '');
    }
    copyStatusIn(null);
    $('drawer-layer').hidden = true;
    $('passwords-open')?.setAttribute('aria-expanded', 'false');
    currentDrawer = null;
    updateResize();
    for (const [node, inert] of drawerBackground) { node.inert = inert; }
    drawerBackground.clear();
    focusScreen();
}
async function openDrawer(name, { restore = false } = {}) {
    const panelEl = $(name + '-drawer');
    if (!panelEl) { return; }
    cancelWatchPan();
    cancelNativeTouch();
    firstInput.cancel();
    firstInput.releasePointer();
    if (!restore && usesDrawerHistory(name)) {
        const state = { ...history.state, ceBrowserDrawer: name };
        if (usesDrawerHistory(history.state?.ceBrowserDrawer)) { history.replaceState(state, ''); }
        else { pushPath(window, location.pathname + location.search + location.hash, state); }
    }
    closeDrawer({ restore: restore || usesDrawerHistory(name) });
    closeMenu();
    currentDrawer = name;
    updateResize();
    $('drawer-layer').hidden = false;
    panelEl.hidden = false;
    // The bar and requests remain actionable above the drawer. Include them in its accessible
    // scope; make the underlying desktop, keyboard proxy and drawer opener inert until close.
    panelEl.setAttribute('aria-owns', [kitPage && 'browser-topbar', 'viewer-bar',
        $('bar-handle') && 'bar-handle', 'control-requests', 'takeover-overlay', 'viewer-toasts'].filter(Boolean).join(' '));
    copyStatusIn(panelEl);        // the one copy status stays in the dialog's accessible tree (#568)
    const bgSel = '.skip-link, #main > :not(#drawer-layer):not(#viewer-bar):not(#bar-handle):not(#control-requests):not(#takeover-overlay):not(#viewer-toasts)';
    for (const node of viewerRoot.querySelectorAll(bgSel)) {
        drawerBackground.set(node, node.inert); node.inert = true;
    }
    $('passwords-open')?.setAttribute('aria-expanded', String(name === 'passwords'));
    panelEl.focus({ preventScroll: true });
    if (name !== 'passwords' && name !== 'files') { return; }
    const root = name === 'passwords' ? $(name + '-drawer') : $(name + '-root');
    if (!mounts.has(name)) {
        if (name === 'files') { root.textContent = 'Loading…'; }
        const mount = name === 'passwords'
            ? import('./om-passwords.js').then(module => module.startPasswords(root, { embedded: true })).then(manager => { passwordManager = manager; })
            : import('./om-files.js').then(module => module.startFiles(root, { embedded: true })).then(manager => { filesManager = manager; });
        mounts.set(name, mount);
    }
    try {
        await mounts.get(name);
        if (name === 'passwords' && currentDrawer !== name) { passwordManager?.suspend(); }
        else if (currentDrawer === name) {
            if (name === 'passwords') { passwordManager?.resume(); panel.refresh?.(); }
            else { filesManager?.refresh(); }
        }
    } catch (e) {
        mounts.delete(name);
        if (name === 'files') { root.textContent = 'Not available (' + (e.code || 'unreachable') + '). Close and open to retry.'; }
        else if ($('pw-status')) { $('pw-status').textContent = 'Not available (' + (e.code || 'unreachable') + '). Close and open to retry.'; }
    }
}

function restoreBrowserDrawer() {
    const name = history.state?.ceBrowserDrawer;
    if (name === currentDrawer) { return; }
    if (usesDrawerHistory(name)) { openDrawer(name, { restore: true }); }
    else if (usesDrawerHistory(currentDrawer)) { closeDrawer({ restore: true }); }
}

// ---------- keyboard for touch screens ----------

function tap(keysym) {
    if (!rfb || (!control && !firstInput.pending)) { return; }
    rfb.sendKey(keysym, null, true);
    rfb.sendKey(keysym, null, false);
    // A one-shot latch stays down through a same-epoch confirmation and its key. If control changed,
    // confirmInputEpoch releases it first; cancellation never consumes the earlier latch's release.
    firstInput.afterReplay(releaseModifiers);
}

// Everything this page holds down on the desktop goes up while it still has control: the keyboard bar's latched
// modifiers and keys still down on a hardware keyboard. The relay also admits those releases after control ends;
// a key left down would affect the agents (a held Ctrl turns their next click into a Ctrl+click). noVNC releases a
// hardware keyboard's keys itself only after it is view-only, when it no longer sends them. True when any was down.
function releaseHeld() {
    const latched = modifiers.size > 0;
    releaseModifiers();
    return firstInput.releaseKeys() || latched;
}

function releaseModifiers() {
    for (const name of modifiers) {
        if (rfb && control) { rfb.sendKey(KeyTable['XK_' + name], null, false); }
        const b = viewerRoot.querySelector('[data-mod="' + name + '"]');
        if (b) { b.setAttribute('aria-pressed', 'false'); }
    }
    modifiers.clear();
}

function typed() {
    const value = kbdInput.value;
    let same = 0;
    while (same < value.length && same < FILL.length && value[same] === FILL[same]) { same++; }
    for (let i = same; i < FILL.length; i++) { tap(KeyTable.XK_BackSpace); }
    for (const ch of value.slice(same)) {
        tap(ch === '\n' ? KeyTable.XK_Return : keysyms.lookup(ch.codePointAt(0)));
    }
    resetKeyboard();
}

function resetKeyboard() {
    kbdInput.value = FILL;
    kbdInput.setSelectionRange(FILL.length, FILL.length);
}

function showKeyboard() {
    $('kbd-bar').hidden = false;
    $('kbd-toggle').setAttribute('aria-pressed', 'true');
    $('kbd-button').setAttribute('aria-pressed', 'true');
    measureBar();
    kbdInput.value = FILL;
    kbdInput.focus();
    kbdInput.setSelectionRange(FILL.length, FILL.length);
}

function hideKeyboard() {
    $('kbd-bar').hidden = true;
    $('kbd-toggle').setAttribute('aria-pressed', 'false');
    $('kbd-button').setAttribute('aria-pressed', 'false');
    measureBar();
    kbdInput.blur();
}

// ---------- the clipboard ----------
//
// While the owner holds control the device's clipboard and the desktop's follow each other, through the RFB
// clipboard messages the server forwards only then (docs/browser/BROWSER-UI.md). A copy on the desktop is written to the
// device's clipboard: navigator.clipboard.writeText needs this page focused, in its secure context. A paste on the
// viewer (Ctrl+V, Cmd+V, Shift+Insert, or Paste in the touch keyboard's field) first gives the desktop the device's
// text, then presses Ctrl+V there. noVNC would send the paste keys at once and cancel the browser's paste, so the page
// takes them before it does and waits for the browser's paste event, which carries the device's text without a
// permission prompt.


function isPasteKey(e) {
    const key = String(e.key || '').toLowerCase();
    return ((e.ctrlKey || e.metaKey) && !e.altKey && key === 'v') || (e.shiftKey && e.key === 'Insert');
}

function copyToDevice(text) {
    if (viewerRoot.isConnected === false || !control || !text || !navigator.clipboard || typeof navigator.clipboard.writeText !== 'function') { return; }
    if (typeof document.hasFocus === 'function' && !document.hasFocus()) { return; }    // refused while unfocused
    navigator.clipboard.writeText(text).catch(() => { /* the device refused the copy */ });
}

// What is down on the desktop now, as [keysym, code] pairs: the keys noVNC holds for a hardware keyboard (with
// the code it sent, so a release repeats the press's scancode: a Mac's Cmd reaches Xvnc as Super by its scancode
// and as Alt_L by its keysym), and the keyboard bar's latches (sent without a code).
function heldKeys() {
    const keyboard = rfb && rfb._keyboard;
    const down = Object.entries((keyboard && keyboard._keyDownList) || {}).map(([code, keysym]) => [keysym, code]);
    for (const name of modifiers) { down.push([KeyTable['XK_' + name], null]); }
    return down;
}

// Ctrl+V on the desktop, whatever is held: Ctrl goes down and up only when neither the keyboard nor the bar holds
// it, and a modifier that would change the shortcut (Alt, Meta, Super, AltGr, a Mac's Cmd) is released for it and
// pressed again, each as it was pressed. Shift may stay: Ctrl+Shift+V also pastes.
function pasteChord() {
    const down = heldKeys();
    const ctrl = down.some(([k, code]) => k === KeyTable.XK_Control_L || k === KeyTable.XK_Control_R
        || code === 'ControlLeft' || code === 'ControlRight');
    const blocking = new Set(CHORD_BLOCKERS.map((name) => KeyTable['XK_' + name]));
    const blockers = down.filter(([k, code]) => blocking.has(k) || /^(Meta|OS|Alt)(Left|Right)$/.test(code || ''));
    for (const [k, code] of blockers) { rfb.sendKey(k, code, false); }
    if (!ctrl) { rfb.sendKey(KeyTable.XK_Control_L, 'ControlLeft', true); }
    rfb.sendKey(KeyTable.XK_v, 'KeyV', true);
    rfb.sendKey(KeyTable.XK_v, 'KeyV', false);
    if (!ctrl) { rfb.sendKey(KeyTable.XK_Control_L, 'ControlLeft', false); }
    for (const [k, code] of blockers) { rfb.sendKey(k, code, true); }
}

function current(attempt) {
    return control && rfb && attempt.rfb === rfb && attempt.period === controlPeriod;
}

function newAttempt() {
    return { rfb, period: controlPeriod, timer: null, done: false, fellBack: false, ended: false };
}

// Runs a paste attempt once, on the connection and in the control period it began in; text is the device's.
function runPaste(attempt, text) {
    if (attempt.done) { return; }
    attempt.done = true;
    clearTimeout(attempt.timer);
    if (paste === attempt) { paste = null; }
    if (!current(attempt)) { return; }
    if (text) { rfb.clipboardPasteFrom(text); }   // before the keys, on the same connection: the desktop has it first
    pasteChord();
}

// The connection, the control period or the window's focus ended: the pending paste never runs, and a paste event
// that still comes for the key held is dropped.
function endPaste() {
    if (paste) {
        paste.done = true;
        paste.ended = true;
        clearTimeout(paste.timer);
        paste = null;
    }
    if (held) { held.attempt.ended = true; }
}

// A new gesture: a paste event from now on is not the answer to the key that was held.
function endGesture() { held = null; }

function onPasteKey(e) {
    held = null;                        // another key went down: a release that never came (a Mac with Cmd held)
                                        // is not waited for, and a paste event from now on is not that key's
    if (!control || !rfb || !isPasteKey(e)) { return; }
    e.stopImmediatePropagation();       // not to noVNC; the browser goes on to its paste event (not prevented)
    if (paste) {                        // a repeat, or another paste key: it takes over
        paste.done = true;
        clearTimeout(paste.timer);
    }
    const attempt = newAttempt();
    attempt.timer = setTimeout(() => {
        attempt.fellBack = true;        // no event: the desktop pastes its own clipboard
        runPaste(attempt, '');
    }, PASTE_WAIT_MS);
    paste = attempt;
    held = { code: e.code || null, attempt };
}

function onPasteKeyUp(e) {
    if (!held) { return; }
    if (held.code !== null && e.code === held.code) {
        held = null;
        e.stopImmediatePropagation();   // noVNC never saw it go down
    } else if (PASTE_MODIFIER_CODE.test(e.code || '')) {
        held = null;                    // its Ctrl, Cmd or Shift went up first
    }
}

function onPaste(e) {
    if (!control || !rfb) { return; }
    if (!(screen.contains(e.target) || e.target === kbdInput)) { return; }  // drawers keep their own paste
    e.preventDefault();
    const text = e.clipboardData ? e.clipboardData.getData('text/plain') : '';
    if (paste && !paste.done) {         // the browser's answer to the key the page took
        runPaste(paste, text);
        return;
    }
    if (held) {                         // a late answer to the key still held: it never pastes a second time
        const attempt = held.attempt;
        if (attempt.fellBack && !attempt.ended && current(attempt) && text) {
            rfb.clipboardPasteFrom(text);   // the desktop pasted its own clipboard: it has the device's text now
        }
        return;
    }
    runPaste(newAttempt(), text);       // the touch field, or a menu paste
}

// ---------- wiring ----------

function focusScreen() {
    if (rfb && desktopConnected && document.visibilityState === 'visible') {
        rfb.focus({ preventScroll: true });
        presence.screenInput();
    }
}
function keepScreenFocus(node) {
    node.addEventListener('click', (e) => {
        if (e.detail !== 0 || (node.id !== 'more-toggle' && node.id !== 'bar-handle' && node.id !== 'control-more')) { focusScreen(); }
    });
    for (const type of ['pointerdown', 'mousedown']) {
        node.addEventListener(type, (e) => {
            if (!e.isTrusted) { return; }
            e.preventDefault();
            // More focuses on click, after a control chip rewrap can no longer move it away from the release.
            if (node.id !== 'more-toggle') { focusScreen(); }
        });
    }
}
// A throw in this group is shown and reported, and the rest of the page still starts (#334).
optional('the controls and the bar', () => {
for (const node of viewerRoot.querySelectorAll('[data-screen-focus]')) { keepScreenFocus(node); }
const tipButtons = new Set();
for (const button of viewerRoot.querySelectorAll('.view-actions .icon-button')) { labelOnTouchHold(button); tipButtons.add(button); }
// The icon-only tools and the toggle name themselves on hover too (#526 v13: every icon has its tooltip).
for (const button of viewerRoot.querySelectorAll('.bar-tools button, .control-toggle button, #stop, #more-toggle, .view-actions .ibtn')) { tipButtons.add(button); }
for (const button of tipButtons) { followTip(button); }
syncResponsiveTitles();
if (typeof globalThis.addEventListener === 'function') { globalThis.addEventListener('resize', syncResponsiveTitles); }
$('takeover').addEventListener('click', (e) => {
    if (secondTap(e)) { return; }
    // Choosing the desktop leaves the modal drawer before its existing focus/readiness guard.
    closeDrawer();
    focusScreen();
    if (!presenceReady || !desktopConnected || !presence.focused()) {
        banner(DESKTOP_FOCUS_MESSAGE); return;
    }
    if (watchOnly || confirmationActive()) { return controlAction('takeover', { confirm: true }); }
    if (agentActive()) { openTakeover(); return; }
    return controlAction('takeover');
});
$('takeover-confirm').addEventListener('click', confirmTakeover);
$('takeover-cancel').addEventListener('click', closeTakeover);
$('takeover-watch').addEventListener('click', () => { watchOnly = true; $('takeover-label').textContent = 'Take over';
    closeTakeover(); syncTakeoverButton(lastStatus?.control); });
$('bar-handle')?.addEventListener('click', (e) => {
    if (barPinned()) { return; }
    const open = $('viewer-bar').hidden;
    setBarOpen(open);
    if (open && e.detail === 0) { $(kitPage ? 'more-toggle' : 'bar-pin')?.focus(); }
});
// The host-only preference contains just "off". The session cookie and Web Storage are outside this path.
try { pinnedBar = !(document.cookie || '').split(';').some(item => item.trim() === BAR_PIN_COOKIE + '=off'); }
catch (e) { /* no stored choice */ }
applyBarPin();
placeActivity();
labelScale();
$('phone-open')?.addEventListener('click', () => {
    location.assign(phonePath());
});
setBarOpen(barPinned() || Boolean(touchBar));
phoneLayout?.addEventListener?.('change', () => { applyBarPin(); placeActivity(); setBarOpen(true); });
$('bar-pin')?.addEventListener('click', () => {
    pinnedBar = !pinnedBar;
    try {
        document.cookie = BAR_PIN_COOKIE + '=off; Path=/; Secure; SameSite=Strict; Max-Age=' + (pinnedBar ? 0 : 31536000);
    } catch (e) { /* keep the choice for this page */ }
    applyBarPin();
    setBarOpen(true);
});
for (const type of ['pointerenter', 'pointermove', 'pointerleave', 'focusin', 'focusout', 'keydown']) {
    $('viewer-bar').addEventListener(type, scheduleBarHide);
    if (kitPage) { $('browser-topbar').addEventListener(type, scheduleBarHide); }
}
if (typeof ResizeObserver !== 'undefined') {
    const observer = new ResizeObserver(measureBar);
    observer.observe($('viewer-bar'));
    observer.observe($('control-requests'));
    observer.observe($('kbd-bar'));
    const dock = viewerRoot.querySelector('.bar-dock');
    if (dock) { observer.observe(dock); }
}
window.addEventListener('resize', () => { measureBar(); noteHostResize(); });
measureBar();
let morePointerActive = false;
let moreTabbingOut = false;
$('more-toggle').addEventListener('click', (e) => {
    closeControlPop();
    const open = $('more-menu').hidden;
    $('more-menu').hidden = !open;
    $('more-toggle').setAttribute('aria-expanded', String(open));
    if (open && e.detail === 0) {
        const items = moreMenuItems();
        focusMoreItem(items[0], items);
    }
    scheduleBarHide();
});
$('more-menu').addEventListener('keydown', (e) => {
    if ($('more-menu').hidden) { return; }
    if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp' && e.key !== 'Home' && e.key !== 'End') { return; }
    const items = moreMenuItems();
    if (!items.length) { return; }
    const idx = items.indexOf(document.activeElement);
    let next = 0;
    if (e.key === 'ArrowDown') { next = idx < 0 ? 0 : (idx + 1) % items.length; }
    else if (e.key === 'ArrowUp') { next = idx < 0 ? items.length - 1 : (idx - 1 + items.length) % items.length; }
    else if (e.key === 'Home') { next = 0; }
    else if (e.key === 'End') { next = items.length - 1; }
    e.preventDefault();
    e.stopPropagation();
    focusMoreItem(items[next], items);
});
$('more-toggle').addEventListener('keydown', (e) => {
    if ($('more-menu').hidden) { return; }
    if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp' && e.key !== 'Home' && e.key !== 'End') { return; }
    const items = moreMenuItems();
    if (!items.length) { return; }
    e.preventDefault();
    e.stopPropagation();
    focusMoreItem(items[e.key === 'ArrowUp' || e.key === 'End' ? items.length - 1 : 0], items);
});
for (const type of ['pointerdown', 'mousedown']) {
    document.addEventListener(type, (e) => {
        if (viewerRoot.isConnected === false) { return; }
        morePointerActive = isMoreNode(e.target);
        moreTabbingOut = false;
    }, true);
}
for (const type of ['pointerup', 'pointercancel', 'mouseup']) {
    document.addEventListener(type, () => { morePointerActive = false; }, true);
}
document.addEventListener('keydown', (e) => {
    if (viewerRoot.isConnected === false) { return; }
    morePointerActive = false;
    if (e.key === 'Tab') {
        moreTabbingOut = true;
        queueMicrotask(() => { moreTabbingOut = false; });
    }
}, true);
document.addEventListener('focusin', (e) => {
    if (viewerRoot.isConnected === false || $('more-menu').hidden || morePointerActive) { return; }
    if (!isMoreNode(e.target)) { closeMenu(); }
});
document.addEventListener('focusout', (e) => {
    if (viewerRoot.isConnected === false || $('more-menu').hidden || morePointerActive) { return; }
    if (!moreTabbingOut || e.relatedTarget !== null) { return; }
    queueMicrotask(() => {
        if (!$('more-menu').hidden && !isMoreNode(document.activeElement)) { closeMenu(); }
    });
});
for (const name of ['files', 'details', 'help']) {
    $(name + '-open')?.addEventListener('click', (e) => {
        if (e?.currentTarget?.tagName === 'A') { e.preventDefault(); }
        openDrawer(name);
    });
}
// Passwords sits in the bar, which stays actionable above the drawer: a second press closes it.
$('passwords-open')?.addEventListener('click', () => (currentDrawer === 'passwords' ? closeDrawer() : openDrawer('passwords')));
$('hold-menu').addEventListener('click', (e) => {
    closeControlPop(); closeMenu(); $('hold').click();
    if (e.detail === 0) { $('control-more').focus(); }          // a pointer Hold leaves focus on the screen
});
$('control-more').addEventListener('click', (e) => {
    const open = $('control-pop').hidden;
    closeMenu();
    $('control-pop').hidden = !open;
    placeActivity();
    $('control-more').setAttribute('aria-expanded', String(open));
    // From the keyboard, focus goes into the popover so Hold control is one Enter away; a pointer keeps the screen.
    if (open && e.detail === 0) { $('hold-menu').focus(); }
});
for (const button of viewerRoot.querySelectorAll('[data-drawer-close]')) { button.addEventListener('click', closeDrawer); }
$('drawer-layer').addEventListener('click', (e) => { if (e.target === $('drawer-layer')) { e.preventDefault(); closeDrawer(); } });
$('kbd-toggle').hidden = !(typeof navigator !== 'undefined' && navigator.maxTouchPoints > 0);
$('kbd-button')?.addEventListener('click', () => { $('kbd-toggle').click(); });
document.addEventListener('pointerdown', (e) => {
    if (!inViewerBar(e.target) && !$('bar-handle')?.contains(e.target)) { closeMenu(); }
    if (!$('control-pop').contains(e.target) && e.target !== $('control-more') && !$('control-more').contains(e.target)) { closeControlPop(); }
}, true);
scheduleBarHide();
$('resume').addEventListener('click', async (e) => {
    if (secondTap(e)) { return; }
    const visit = surfaceVisit;
    focusScreen();
    if (releaseHeld()) { await new Promise((resolve) => setTimeout(resolve, RELEASE_SETTLE_MS)); }
    controlAction('resume', {}, visit);
});
for (const id of ['stop', 'takeover-stop']) {
    $(id)?.addEventListener('click', (e) => {
        const btn = e?.currentTarget || $(id);
        if (btn?.disabled || btn?.getAttribute?.('aria-disabled') === 'true' || btn?.hasAttribute?.('data-unproved')) {
            return;
        }
        focusScreen();
        closeTakeover();
        return controlAction('stop');
    });
}
$('hold').addEventListener('click', () => {
    focusScreen();
    return controlAction(pick(lastStatus || {}, 'control.presence.held') ? 'unhold' : 'hold');
});
$('idle-cancel').addEventListener('click', () => {
    focusScreen();
    presence.cancelIdle().catch(() => banner('Idle handoff could not be cancelled.'));
});
$('reconnect').addEventListener('click', (e) => {
    if (e?.currentTarget?.tagName === 'A') { e.preventDefault(); }
    closeMenu();
    reconnectFocus = true;
    retry = 1000;
    connect({ manual: true });
});
for (const id of ['scale-toggle', 'scale-button']) {
    $(id)?.addEventListener('click', (e) => {
        if (e?.currentTarget?.tagName === 'A') { e.preventDefault(); }
        closeMenu();
        setFitMode(!fit);
    });
}
for (const id of ['full-toggle', 'full-button']) {
    $(id)?.addEventListener('click', (e) => {
        if (e?.currentTarget?.tagName === 'A') { e.preventDefault(); }
        closeMenu();
        if (document.fullscreenElement) { document.exitFullscreen(); }
        else { enterFullscreen().catch(() => banner('Full screen is not available here.')); }
    });
}
document.addEventListener('fullscreenchange', () => {
    const full = Boolean(document.fullscreenElement);
    const label = full ? 'Exit full screen' : 'Full screen';
    $('full-label').textContent = label;
    labelViewButton('full-button', full, label);
});
$('kbd-toggle').addEventListener('click', () => {
    closeDrawer(); closeMenu();
    return $('kbd-bar').hidden ? showKeyboard() : hideKeyboard();
});
kbdInput.addEventListener('input', (e) => { if (!e.isComposing) { typed(); } });
kbdInput.addEventListener('compositionend', typed);
kbdInput.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); tap(KeyTable.XK_Return); }
});
for (const b of viewerRoot.querySelectorAll('#kbd-bar [data-key], #kbd-bar [data-mod]')) {
    for (const type of ['pointerdown', 'mousedown']) {
        b.addEventListener(type, (e) => {
            if (e.isTrusted) { e.preventDefault(); if (control && !checkingControl) { kbdInput.focus(); } }
        });
    }
}
for (const b of viewerRoot.querySelectorAll('#kbd-bar [data-key]')) {
    b.addEventListener('click', () => {
        if (!control || checkingControl) { return; }
        tap(KeyTable['XK_' + b.dataset.key]); kbdInput.focus();
    });
}
for (const b of viewerRoot.querySelectorAll('#kbd-bar [data-mod]')) {
    b.addEventListener('click', () => {
        const name = b.dataset.mod;
        if (!rfb || !control || checkingControl) { return; }
        if (modifiers.has(name)) {
            modifiers.delete(name);
            rfb.sendKey(KeyTable['XK_' + name], null, false);
            b.setAttribute('aria-pressed', 'false');
        } else {
            modifiers.add(name);
            rfb.sendKey(KeyTable['XK_' + name], null, true);
            b.setAttribute('aria-pressed', 'true');
        }
        kbdInput.focus();
    });
}
});
// A modal gesture is consumed before either FirstInput or noVNC sees it. Keep each key swallowed
// through its release even when Enter/Esc closes the prompt synchronously or takeover finishes first.
function dropEvent(e) {
    // An input/composition event is not cancellable: erase its DOM edit as well as dropping
    // its translation, or the next Android character would replay the dropped text.
    if (e.target === kbdInput) { resetKeyboard(); }
    e.preventDefault(); e.stopImmediatePropagation();
}
function screenEvent(e) {
    return screen.contains(e.target) || e.target === kbdInput || $('kbd-bar').contains(e.target) ||
        (screen.contains(document.captureElement) && e.target === $('noVNC_mouse_capture_elem'));
}
function cancelWatchPan() {
    cancelOffer();                              // a held tap offer belongs to the gesture and the moment it began in
    cancelPanPress();
}
function cancelPanPress() {
    if (watchMouse) { watchMouse.cancelled = true; }
    if (desktopTouch && !desktopTouch.native) { desktopTouch.cancelled = true; }
}

function canWatchPan(target) {
    return watchPanEnabled && rfb?.clippingViewport && desktopConnected && target === rfb._canvas &&
        !takeoverOpen && !takeoverBusy && !currentDrawer && !swallowedMouse && !swallowedTouch;
}

// The captured mouse press stays in the viewer until it ends. A drag never reserves desktop input.
function watchMouseInput(e) {
    if (!e.isTrusted || e.sourceCapabilities?.firesTouchEvents) { return false; }
    const type = e.type;
    const press = watchMouse;
    if (press && e.target === press.canvas && ['mousedown', 'mousemove', 'mouseup'].includes(type)) {
        dropEvent(e); return true;
    }
    if (e.pointerType !== 'mouse') { return false; }
    // A fresh press retires a capture whose release happened outside the page.
    if (type === 'pointerdown' && e.pointerId === press?.id) { watchMouse = null; }
    if (type === 'pointerdown' && canWatchPan(e.target) && e.isPrimary && !(e.sourceCapabilities?.firesTouchEvents ?? Date.now() < mouseSuppressedUntil)) {
        dropEvent(e);
        endGesture();
        rfb._canvas.setPointerCapture(e.pointerId);
        clearTimeout(rfb._mouseMoveTimer);
        rfb._mouseMoveTimer = null;
        watchMouse = { rfb, canvas: rfb._canvas, id: e.pointerId, button: e.button, buttons: e.buttons,
            x: e.clientX, y: e.clientY, moved: false, cancelled: Boolean(firstInput.pending), canClick: presenceReady };
        return true;
    }
    if (!press || press.id !== e.pointerId || !['pointermove', 'pointerup', 'pointercancel'].includes(type)) { return false; }
    dropEvent(e);
    const released = type === 'pointerup';
    if (released || type === 'pointercancel' || e.buttons === 0) { watchMouse = null; }
    if (type === 'pointercancel' || press.cancelled || firstInput.pending || press.rfb !== rfb || !rfb.clippingViewport ||
        (released ? e.button !== press.button : e.buttons !== press.buttons)) {
        press.cancelled = true; return true;
    }
    const dx = press.x - e.clientX, dy = press.y - e.clientY;
    if (press.moved || Math.max(Math.abs(dx), Math.abs(dy)) > 10 * (window.devicePixelRatio || 1)) {
        const s = rfb._display.scale || 1;
        rfb._display.viewportChangePos(dx / s, dy / s);
        press.moved = true;
        press.x = e.clientX;
        press.y = e.clientY;
    } else if (released && press.canClick && !watchOnly && document.elementFromPoint(e.clientX, e.clientY) === press.canvas) {
        completeWatchClick(e, press, press.buttons);
    }
    return true;
}

function cancelNativeTouch() {
    const press = desktopTouch;
    if (!press?.native) { return; }
    const gestures = press.rfb._gestures;
    if (press.rfb !== rfb || gestures._target !== press.canvas) {
        desktopTouch = null;
        return;
    }
    if (press.cancelled) { return; }
    press.cancelled = true;
    if (firstInput.pending && touchAttempt?.attempt === firstInput.pending) { firstInput.cancel(); }
    touchAttempt = null;
    // noVNC saw these contacts start. Cancel each one while the old input guard can still release a held button.
    for (const t of press.contacts) {
        gestures._touchCancel(t.identifier, t.clientX, t.clientY);
    }
}

function compatibilityMouse(e) {
    const type = e.type;
    return (['mousedown', 'mouseup', 'click'].includes(type) ||
        (['pointerdown', 'pointerup'].includes(type) && e.pointerType === 'mouse')) &&
        (e.sourceCapabilities?.firesTouchEvents ?? Date.now() < mouseSuppressedUntil);
}

// Native TouchEvents keep the canvas target until the last contact ends, even when control changes.
function watchTouchInput(e) {
    if (!e.isTrusted) { return false; }
    const type = e.type;
    const press = desktopTouch;
    const onCanvas = press && e.target === press.canvas;
    if (e.pointerType === 'touch') {
        // A touch-generated PointerEvent cannot decide takeover ahead of the native sequence.
        const routedHere = onCanvas && (!press.native || press.cancelled);
        if (!routedHere && (type !== 'pointerdown' || onCanvas || !canWatchPan(e.target))) { return false; }
        dropEvent(e); return true;
    }
    if (!e.targetTouches) { return false; }
    if (type === 'touchstart' && press && !press.native && e.touches.length > 1) { press.cancelled = true; }
    if (!onCanvas) {
        if (type !== 'touchstart' || !canWatchPan(e.target)) { return false; }
        const t = e.changedTouches[0];
        desktopTouch = { rfb, canvas: e.target, id: t.identifier, x: t.clientX, y: t.clientY, at: e.timeStamp,
            moved: false, cancelled: e.touches.length !== 1 || Boolean(firstInput.pending), canClick: presenceReady };
        endGesture();
        clearTimeout(rfb._mouseMoveTimer);
        rfb._mouseMoveTimer = null;
    }
    if (onCanvas && press.native && !press.cancelled) {
        press.contacts = e.targetTouches;
        if (!press.contacts.length) { desktopTouch = null; }
        return false;
    }
    dropEvent(e);
    mouseSuppressedUntil = Date.now() + 800;
    if (type === 'touchstart') { return true; }
    const terminal = type === 'touchend' || type === 'touchcancel';
    if (terminal && !e.targetTouches.length) { desktopTouch = null; }
    if (terminal && !e.touches.length) { swallowedTouch = false; }
    if (type === 'touchcancel' || press.cancelled || firstInput.pending || press.rfb !== rfb || !rfb.clippingViewport) {
        press.cancelled = true; return true;
    }
    const t = [...e.changedTouches].find(contact => contact.identifier === press.id);
    if (!t) { return true; }
    const dx = press.x - t.clientX, dy = press.y - t.clientY;
    if (press.moved || Math.hypot(dx, dy) >= TOUCH_TAP_SLOP) {
        // Display floors deltas. Round positions first so reversing a fractional move cancels it.
        const s = rfb._display.scale || 1;
        rfb._display.viewportChangePos(Math.round(press.x / s) - Math.round(t.clientX / s), Math.round(press.y / s) - Math.round(t.clientY / s));
        press.moved = true;
        press.x = t.clientX;
        press.y = t.clientY;
    } else if (terminal && !e.touches.length && press.canClick && !watchOnly && e.timeStamp - press.at < TOUCH_TAP_MS &&
        document.elementFromPoint(t.clientX, t.clientY) === press.canvas) {
        offerAfterTap(() => {
            if (press.rfb === rfb && !control && !takeoverOpen && !takeoverBusy && !watchOnly && !currentDrawer) {
                completeWatchClick({ clientX: press.x, clientY: press.y }, press, 1);
            }
        });
    }
    return true;
}

function completeWatchClick(e, press, buttons) {
    if (agentActive() && !confirmationActive()) { openTakeover(); return; }
    const attempt = beginInput(true);
    if (!attempt) { return; }
    const bounds = press.canvas.getBoundingClientRect();
    const x = e.clientX - bounds.left, y = e.clientY - bounds.top;
    const display = rfb._display;
    const desktopX = display.absX(x), desktopY = display.absY(y);
    // A resize can move or remove the clicked desktop pixel before takeover is acknowledged.
    attempt.sameDesktopPoint = () => desktopX >= 0 && desktopX < display.width && desktopY >= 0 && desktopY < display.height &&
        display.absX(x) === desktopX && display.absY(y) === desktopY;
    rfb._handleMouseButton(x, y, RFB._convertButtonMask(buttons));
    rfb._handleMouseButton(x, y, 0);
    firstInput.complete(attempt);
}

function blockDesktopInput(e, fromScreen = false) {
    const type = e.type;
    const keyboard = ['keydown', 'keyup', 'keypress'].includes(type);
    const key = e.code || e.key || 'unknown';
    if (keyboard && swallowedKeys.has(key)) {
        if (type === 'keyup') { swallowedKeys.delete(key); }
        dropEvent(e); return true;
    }
    if (keyboard && takeoverOpen) {
        dropEvent(e);
        if (type === 'keydown') {
            swallowedKeys.add(key);
            if (!e.repeat && e.key === 'Enter') { confirmTakeover(); }
            else if (!e.repeat && e.key === 'Escape') { closeTakeover(); }
        }
        return true;
    }
    // The opening press can release over the newly shown overlay or on the page body.
    // Complete its suppression globally so it cannot activate a prompt button or swallow the NEXT owned click.
    if (!keyboard && (swallowedMouse || swallowedTouch)) {
        if (type === 'click') { swallowedMouse = false; }
        if (type === 'touchend' || type === 'touchcancel') {
            swallowedTouch = Boolean(e.touches?.length);
            mouseSuppressedUntil = Date.now() + 800;
            if (!swallowedTouch && overlayTap) {
                overlayTap = false;
                if (type === 'touchend' && touchTap) {
                    offerAfterTap(() => {
                        if (!control && agentActive() && !confirmationActive() && !takeoverOpen && !takeoverBusy && !watchOnly &&
                            !currentDrawer) { openTakeover(); }
                    });
                }
            }
        }
        if (type === 'pointercancel' && e.pointerType !== 'touch') { swallowedMouse = false; }
        dropEvent(e); return true;
    }
    if (!fromScreen && !screenEvent(e)) { return false; }
    const start = ['pointerdown', 'mousedown', 'touchstart', 'keydown', 'input', 'compositionend', 'paste'].includes(type);
    const needsOverlay = start && e.isTrusted && agentActive() && !confirmationActive() && !control;
    if (takeoverOpen || takeoverBusy || watchOnly || needsOverlay) {
        if (type === 'keydown') { swallowedKeys.add(key); }
        if (type === 'pointerdown' && e.pointerType !== 'touch' || type === 'mousedown') { swallowedMouse = true; }
        // Only starts latch suppression; late pointer events can follow the last TouchEvent.
        const touch = type === 'touchstart' || type === 'pointerdown' && e.pointerType === 'touch';
        if (touch) { swallowedTouch = true; }
        dropEvent(e);
        // A touch asks only when it ends as a tap (#526 slice 4): a pinch or drag while an agent works stays a view.
        if (needsOverlay && !takeoverOpen && !takeoverBusy && !watchOnly) {
            if (touch) { overlayTap = true; } else { openTakeover(); }
        }
        return true;
    }
    return false;
}
// A throw in this group is shown and reported, and the rest of the page still starts (#334).
optional('the desktop input filters', () => {
for (const type of ['keydown', 'keyup', 'keypress', 'pointerdown', 'pointerup', 'pointermove', 'pointercancel',
    'mousedown', 'mouseup', 'mousemove', 'click', 'dblclick', 'touchstart', 'touchmove', 'touchend', 'touchcancel',
    'wheel', 'contextmenu', 'input', 'compositionend', 'paste']) {
    document.addEventListener(type, (e) => {
        if (viewerRoot.isConnected === false) return;
        if (type === 'keydown' && e.key === 'Escape') {
            const key = e.code || e.key;
            if (e.repeat && swallowedKeys.has(key)) { dropEvent(e); return; }
            // A fresh press ends the old suppression even if keyup happened outside the viewer.
            if (!e.repeat) { swallowedKeys.delete(key); }
        }
        let closedMoreOutside = false;
        if (type === 'keydown' && e.key === 'Escape' && !$('more-menu').hidden && !takeoverOpen) {
            const fromMenu = isMoreNode(e.target)
                || ((e.target === document || e.target === document.body || e.target === document.documentElement)
                    && isMoreNode(document.activeElement));
            if (fromMenu) {
                swallowedKeys.add(e.code || e.key); dropEvent(e); closeMenu();
                $('more-toggle').focus({ preventScroll: true });
                return;
            }
            closeMenu();
            if (!currentDrawer && $('control-pop').hidden && screenEvent(e)) {
                swallowedKeys.add(e.code || e.key); dropEvent(e);
                return;
            }
            closedMoreOutside = true;
        }
        if (type === 'keydown' && e.key === 'Escape' && currentDrawer) {
            swallowedKeys.add(e.code || e.key); dropEvent(e); closeDrawer(); return;
        }
        if (type === 'keydown' && e.key === 'Escape' && !$('control-pop').hidden && !takeoverOpen) {
            swallowedKeys.add(e.code || e.key); dropEvent(e); closeControlPop(); $('control-more').focus(); return;
        }
        if (type === 'keydown' && e.key === 'Escape' && !closedMoreOutside && !barPinned() && !$('viewer-bar').hidden && !takeoverOpen) {
            const fromBar = inViewerBar(document.activeElement);
            swallowedKeys.add(e.code || e.key); dropEvent(e); setBarOpen(false);
            if (fromBar) { $('bar-handle').focus(); }
            return;
        }
        // A request never receives keyboard actions, even if a browser moves focus to one of its buttons.
        if (['keydown', 'keyup', 'keypress'].includes(type) && $('control-requests').contains(e.target)) {
            dropEvent(e); focusScreen(); return;
        }
        // Reject touch-generated mouse events before they can open takeover at document capture.
        if (e.isTrusted && e.target === rfb?._canvas && compatibilityMouse(e)) { dropEvent(e); return; }
        if (watchMouseInput(e) || watchTouchInput(e) || blockDesktopInput(e)) { return; }
        if (type === 'touchstart' && e.isTrusted && e.targetTouches && e.target === rfb?._canvas && desktopTouch?.canvas !== e.target) {
            desktopTouch = { rfb, canvas: e.target, contacts: e.targetTouches, native: true, cancelled: false };
        }
    }, { capture: true, passive: false });
}
document.addEventListener('lostpointercapture', (e) => {
    if (e.isTrusted && watchMouse && e.pointerId === watchMouse.id) { watchMouse.cancelled = true; }
}, true);
// Capture, on the screen around noVNC's canvas: these run before noVNC's own key handlers on the canvas.
screen.addEventListener('keydown', onPasteKey, true);
screen.addEventListener('keyup', onPasteKeyUp, true);
document.addEventListener('paste', onPaste, true);
for (const type of ['pointerdown', 'touchstart', 'contextmenu']) { document.addEventListener(type, endGesture, true); }
window.addEventListener('focus', endGesture);
window.addEventListener('blur', endPaste);
});
function reportInput() {
    if (Date.now() - lastInputReport >= 1000) { lastInputReport = Date.now(); presence.report('activity'); }
}
// Capture runs before noVNC focuses its canvas. Only this trusted gesture may focus and retry;
// lifecycle focus/hello never starts an attempt. FirstInput rechecks every guard before request AND replay.
function beginInput(deferred) {
    // Even an already-focused document may have a drawer focused. Focus BEFORE valid(),
    // translation and request; a rejected native focus cannot authorize this gesture.
    if (presenceReady) { focusScreen(); }
    if (takeoverOpen || takeoverBusy || watchOnly) { return null; }
    return firstInput.begin(deferred, checkingControl);
}
function cancelPointer() {
    if (firstInput.pending && (firstInput.pending === pointerAttempt?.attempt || firstInput.pending === touchAttempt?.attempt)) {
        firstInput.cancel();
    }
    pointerAttempt = touchAttempt = null;
}
// noVNC setCapture puts an overlay outside #screen. Observe the ORIGINAL trusted release here;
// its canvas mouseup clone is untrusted. A global release can only settle the matching viewport press.
// A throw in this group is shown and reported, and the rest of the page still starts (#334).
optional('the input gestures', () => {
for (const type of ['pointerup', 'mouseup', 'pointercancel']) {
    window.addEventListener(type, (e) => {
        const press = pointerAttempt;
        if (!e.isTrusted || !press || press.attempt !== firstInput.pending || e.pointerType === 'touch' ||
            e.sourceCapabilities?.firesTouchEvents ||
            (press.pointer ? type === 'mouseup' || e.pointerId !== press.id || e.pointerType !== press.kind : type !== 'mouseup') ||
            // pointerup ends the whole pointer: a chord's last button may differ from pointerdown.
            (type === 'pointerup' && e.buttons !== 0) ||
            (type === 'mouseup' && e.button !== press.button) || e.timeStamp < press.at) { return; }
        if (type === 'pointercancel') { cancelPointer(); return; }
        pointerAttempt = null;
        firstInput.complete(press.attempt);
    }, { capture: true });
}
const handleScreenInput = (eventType, e) => {
    const type = String(e?.type || eventType || '');
    if (!e.isTrusted) { return; }
    if (blockDesktopInput(e, true)) { return; }
    // touchstart prevents the browser's compatibility mouse events in noVNC. Also reject engines
    // that still deliver them, including after a canceled touch, before noVNC can translate a second click.
    if (compatibilityMouse(e)) {
        e.preventDefault(); e.stopImmediatePropagation(); return;
    }
    if ((type.startsWith('touch')) || e.pointerType === 'touch') { mouseSuppressedUntil = Date.now() + 800; }
    if (type === 'pointercancel' || type === 'touchcancel') {
        // Non-touch cancellation was correlated at window capture, including on the canvas.
        if (type === 'touchcancel' || e.pointerType === 'touch') { cancelPointer(); }
        if (control && presenceReady && rfb) {
            releaseHeld();
            clearTimeout(rfb._mouseMoveTimer);
            rfb._mouseMoveTimer = null;
            if (rfb._mouseButtonMask) { rfb._handleMouseButton(rfb._mousePos.x, rfb._mousePos.y, 0); }
        }
        return;
    }
    if (['pointerdown', 'mousedown', 'touchstart', 'keydown'].includes(type) &&
        presenceReady && !presence.focused()) { focusScreen(); }
    if (control && presenceReady) { reportInput(); }
    if (type === 'touchmove' && touchAttempt) {
        const t = [...e.changedTouches].find(t => t.identifier === touchAttempt.id);
        // Match noVNC's tap slop; tiny finger jitter remains a tap.
        if (t && Math.hypot(t.clientX - touchAttempt.x, t.clientY - touchAttempt.y) >= TOUCH_TAP_SLOP) { cancelPointer(); }
    } else if (type === 'touchend' && touchAttempt) {
        const tap = touchAttempt;
        if (e.touches.length || Date.now() - tap.at >= TOUCH_TAP_MS) { cancelPointer(); return; }
        touchAttempt = null;
        offerAfterTap(() => firstInput.complete(tap.attempt), tap.attempt);
    } else if (!control || !presenceReady || checkingControl) {
        if (type === 'keydown') { beginInput(false); }
        else if (type === 'touchstart') {
            // Watching admits a completed single tap only, never a canceled touch, drag, scroll or longpress.
            if (touchAttempt && touchAttempt.attempt !== firstInput.pending) { touchAttempt = null; }
            if (e.touches.length !== 1 || touchAttempt) { cancelPointer(); return; }
            const t = e.touches[0];
            touchAttempt = { attempt: beginInput(true), id: t.identifier, x: t.clientX, y: t.clientY, at: Date.now() };
        } else if ((type === 'pointerdown' && e.pointerType !== 'touch') || type === 'mousedown') {
            if (pointerAttempt?.attempt !== firstInput.pending) { pointerAttempt = null; }
            if (!pointerAttempt) {
                const attempt = beginInput(true);
                if (attempt) { pointerAttempt = { attempt, pointer: type === 'pointerdown', id: e.pointerId,
                    kind: e.pointerType, button: e.button, at: e.timeStamp }; }
            }
        }
    }
};
for (const type of ['pointerdown', 'mousedown', 'mouseup', 'click', 'touchstart', 'touchmove', 'touchend',
    'pointerup', 'pointercancel', 'touchcancel', 'keydown', 'wheel', 'pointermove']) {
    screen.addEventListener(type, e => handleScreenInput(type, e), { capture: true, passive: false });
}
// Android's hidden textarea is an input proxy for the screen, not an unrelated page control.
// Its trusted input event carries the first committed character (compositionend is followed by
// input); reserve before typed() translates it, without moving focus away from the real keyboard.
for (const type of ['keydown', 'input', 'compositionend']) {
    kbdInput.addEventListener(type, (e) => {
        if (!e.isTrusted || e.isComposing) { return; }
        if (blockDesktopInput(e, true)) { return; }
        if (!control || !presenceReady || checkingControl) { firstInput.begin(false, checkingControl); }
        else { reportInput(); }
    }, true);
}
for (const target of [$('kbd-bar')]) {
    for (const type of ['pointerdown', 'keydown', 'input']) {
        target.addEventListener(type, (e) => { if (e.isTrusted && control && presenceReady) { reportInput(); } }, true);
    }
}
window.addEventListener('blur', () => { cancelWatchPan(); firstInput.cancel(); });
document.addEventListener('visibilitychange', () => {
    if (document.visibilityState !== 'visible') { cancelWatchPan(); firstInput.cancel(); }
    else { refresh(); }
});
window.addEventListener('pagehide', () => { cancelWatchPan(); firstInput.cancel(); });
});
function releaseMouse() {
    firstInput.releasePointer();
    if (rfb?._canvas && document.captureElement === rfb._canvas) releaseCapture();
    const press = watchMouse;
    watchMouse = null;
    if (press?.canvas.hasPointerCapture?.(press.id)) press.canvas.releasePointerCapture(press.id);
}

const releaseInput = () => { endPaste(); endGesture(); releaseHeld(); releaseMouse(); };
window.addEventListener('pagehide', () => setViewerActive(false));
function setViewerActive(active) {
    if (active !== viewerActive) { surfaceVisit += 1; }
    if (!active) {
        cancelWatchPan();
        cancelNativeTouch();
        releaseInput();
        firstInput.cancel();
        if (currentDrawer === 'passwords') closeDrawer();
    }
    viewerActive = active;
    updateConnectionChipVisibility();
    presence.scopeChanged();
    updateResize();
}
window.addEventListener('pageshow', () => { if (!viewerActive) setViewerActive(true); });

// ---------- local zoom gestures (#526 slice 4) ----------
// Pinch zooms the picture on this device in every mode; two fingers move a zoomed view while you control; one finger
// scrolls the page under it while you control (long press stays a right-click, a two-finger tap the right button).
// While watching, a double-tap goes back to 100%. None of it sends input to the
// desktop: noVNC's gesture handler still receives the touches, but its pinch and two-finger gesture events are stopped
// before RFB acts on them, and the second tap of a watching double-tap offers nothing.
let pinch = null;               // {d0, z0, x, y, cx, cy, started}: two fingers on the desktop
let tapTrack = null;            // the current one-finger contact on the desktop: {x, y, at, moved, multi}
let pinchFrame = null;
let scrollDrag = null;          // a one-finger drag while you control: the finger's last consumed position
let localGesture = false;       // this touch sequence zoomed or moved the view: its two-finger tap is no right-click
const SCROLL_STEP = 50;         // CSS px of finger travel per wheel click at 100%, as noVNC's two-finger scroll
function onScreen(node) { return Boolean(rfb && node && screen.contains(node)); }
// A contact without its own target (some engines and synthetic events) counts where its event landed.
function desktopTouches(e) { return [...(e.touches || [])].filter(t => onScreen(t.target ?? e.target)); }
function pinchTouches(e) {
    if (!pinch) { return []; }
    const list = [...(e.touches || [])];
    const [id0, id1] = pinch.ids || [];
    if (id0 !== undefined && id1 !== undefined && id0 !== id1) {
        const a = list.find(t => t.identifier === id0);
        const b = list.find(t => t.identifier === id1);
        return a && b ? [a, b] : [];
    }
    const on = desktopTouches(e);
    return on.length === 2 ? on : [];
}
function twoPoints(ts) {
    const [a, b] = ts;
    return { x: (a.clientX + b.clientX) / 2, y: (a.clientY + b.clientY) / 2, d: Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY) };
}
function startPinch(ts) {
    if (ts.length < 2) { return; }
    const d = rfb._display, box = rfb._canvas.getBoundingClientRect();
    const raw = twoPoints(ts);
    pinch = {
        ids: [ts[0].identifier, ts[1].identifier],
        d0: Math.max(1, raw.d),
        z0: zoom,
        x: d.absX(raw.x - box.left),
        y: d.absY(raw.y - box.top),
        cx: raw.x,
        cy: raw.y,
        started: false,
    };
}
function movePinch(ts) {
    const d = rfb?._display;
    if (!pinch || !d?.width || ts.length < 2) { return; }
    const m = twoPoints(ts);
    const ratio = m.d / pinch.d0;
    // A two-finger tap stays a tap: small jitter neither zooms nor moves the view.
    if (!pinch.started && Math.abs(ratio - 1) < 0.08 && !(control && Math.hypot(m.x - pinch.cx, m.y - pinch.cy) > 12)) { return; }
    pinch.started = true;
    localGesture = true;
    zoom = Math.min(ZOOM_MAX, Math.max(1, pinch.z0 * ratio));
    // While you control the fingers also carry the view; while watching it zooms about where the pinch began.
    const place = { x: pinch.x, y: pinch.y, cx: control ? m.x : pinch.cx, cy: control ? m.y : pinch.cy };
    if (pinchFrame !== null) { pinchFrame.place = place; return; }
    pinchFrame = { place };
    requestAnimationFrame(() => {
        const frame = pinchFrame;
        pinchFrame = null;
        if (!rfb || !frame) { return; }
        if (!pinching) { pinching = true; cancelWatchPan(); applyViewMode(frame.place); }
        else { applyZoom(frame.place); renderZoom(); }
    });
}
function endPinch() {
    pinch = null;
    const settle = () => {
        if (!pinching) { return; }
        pinching = false;
        if (zoom < 1.05) { zoom = 1; }
        applyViewMode();
    };
    if (pinchFrame !== null) { requestAnimationFrame(settle); } else { settle(); }
}
function nearLastTap(x, y, at) {
    return !control && lastTap && at - lastTap.at < DOUBLE_TAP_WAIT_MS && Math.hypot(x - lastTap.x, y - lastTap.y) < DOUBLE_TAP_SLOP &&
        doubleTapActs() && !takeoverOpen;
}
function zoomTouch(e) {
    if (!e.isTrusted || !rfb || typeof e.type !== 'string') { return; }
    const type = e.type;
    const touches = e.touches || [];             // pointer events, and synthetic events, carry no touch list
    const pointer = type.startsWith('pointer');
    if (pointer && e.pointerType !== 'touch') { return; }
    if (type === 'pointerdown') {
        if (e.isPrimary) { overlayTap = false; }  // a new touch sequence: its own pointerdown comes before its touchstart
        return;
    }
    if (pointer) { return; }
    if (type === 'touchstart') {
        touchTap = null;
        const on = desktopTouches(e);
        if (touches.length === 1) { localGesture = false; }
        if (touches.length === 1 && on.length === 1) {
            const t = on[0];
            // A new touch ends a held offer and its first input, before this touch asks for its own. Near the last
            // watching tap it may be a double-tap's second tap: that is decided when it ends (review a10 A2).
            const second = nearLastTap(t.clientX, t.clientY, e.timeStamp);
            cancelOffer();
            if (!swallowedTouch) { overlayTap = false; }
            tapTrack = { x: t.clientX, y: t.clientY, at: e.timeStamp, moved: false, multi: false, second };
        } else if (tapTrack) { tapTrack.multi = true; }
        if (touches.length === 2 && on.length === 2 && rfb._display?.width) { startPinch(on); }
        else if (touches.length !== 2) { pinch = null; }
        return;
    }
    if (type === 'touchmove') {
        if (pinch && touches.length === 2) {
            const active = pinchTouches(e);
            if (active.length === 2) { movePinch(active); }
        }
        const t = tapTrack && touches.length === 1 ? touches[0] : null;
        if (t && Math.hypot(t.clientX - tapTrack.x, t.clientY - tapTrack.y) >= TOUCH_TAP_SLOP) { tapTrack.moved = true; }
        return;
    }
    // touchend, touchcancel
    if (touches.length < 2 && pinch) { endPinch(); }
    if (!touches.length) {
        const t = tapTrack;
        tapTrack = null;
        const tap = type === 'touchend' && t && !t.moved && !t.multi && e.timeStamp - t.at < TOUCH_TAP_MS;
        // Only a second touch that ends as a tap (one finger, no move past the slop, within the tap time) makes a
        // double-tap; its own offer of control and first input are then dropped (offerAfterTap).
        const double = tap && t.second && !control && doubleTapActs() && !takeoverOpen;
        touchTap = tap ? { x: t.x, y: t.y, at: e.timeStamp, double } : null;
        lastTap = tap && !control && !double ? touchTap : null;
        if (double) { resetZoom(); }
    }
}
// noVNC's gestures on the canvas, at capture on the screen around it: a pinch or two-finger drag is this device's view
// only; a one-finger drag scrolls with wheel clicks at the finger (natural direction).
function scrollGesture(e) {
    const r = rfb;
    if (!r || e.target !== r._canvas) { return; }
    const box = r._canvas.getBoundingClientRect();
    const x = e.detail.clientX - box.left, y = e.detail.clientY - box.top;
    if (e.type === 'gesturestart') {
        scrollDrag = { x: e.detail.clientX, y: e.detail.clientY };
        r._handleMouseMove(x, y);
        return;
    }
    if (e.type === 'gestureend' || !scrollDrag) { scrollDrag = null; return; }
    const step = Math.max(8, SCROLL_STEP * (r._display.scale || 1));
    const wheel = (mask) => { r._handleMouseButton(x, y, mask); r._handleMouseButton(x, y, 0); };
    for (; e.detail.clientY - scrollDrag.y <= -step; scrollDrag.y -= step) { wheel(0x10); }   // finger up: down the page
    for (; e.detail.clientY - scrollDrag.y >= step; scrollDrag.y += step) { wheel(0x08); }
    for (; e.detail.clientX - scrollDrag.x <= -step; scrollDrag.x -= step) { wheel(0x40); }   // finger left: to the right
    for (; e.detail.clientX - scrollDrag.x >= step; scrollDrag.x += step) { wheel(0x20); }
}
optional('the zoom gestures', () => {
for (const type of ['pointerdown', 'pointermove', 'pointerup', 'pointercancel', 'touchstart', 'touchmove', 'touchend', 'touchcancel']) {
    window.addEventListener(type, zoomTouch, { capture: true, passive: false });
}
for (const type of ['gesturestart', 'gesturemove', 'gestureend']) {
    screen.addEventListener(type, (e) => {
        const kind = e.detail?.type;
        if (kind === 'pinch' || kind === 'twodrag' || (kind === 'twotap' && localGesture)) { e.stopPropagation(); return; }
        if (kind === 'drag') { e.stopPropagation(); scrollGesture(e); }
    }, true);
}
// A desktop double-click while watching does what a double-tap does. Its first click has already offered control,
// so this acts after Watch only or when that offer did nothing; while you control it is the desktop's double-click.
window.addEventListener('dblclick', (e) => {
    if (!e.isTrusted || control || !onScreen(e.target) || !doubleTapActs() || takeoverOpen) { return; }
    // A touch double-tap has already acted; its compatibility dblclick must not undo it (review a11 N1).
    if (e.sourceCapabilities?.firesTouchEvents ?? Date.now() < mouseSuppressedUntil) { return; }
    resetZoom();
}, true);
$('zoom-chip')?.addEventListener('click', resetZoom);
renderZoom();
if (kitPage) {
    window.addEventListener('popstate', restoreBrowserDrawer);
    restoreBrowserDrawer();
}
});

boot?.started();
