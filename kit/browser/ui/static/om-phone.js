// The Phone template owns the selected device, its live picture and the controls that act on it.
// Three rules keep what you see and what reaches the phone in step:
// - Control. Stop is offered as soon as a phone is selected, before its first picture and while Give back waits.
//   Every control change moves the view's revision on when it starts and when it settles; a frame, or its refusal,
//   asked for at an older revision is dropped, and only the latest change's reply or refusal shows. Give back sends
//   the phone's control version it was decided at, so the controller refuses it after any later change.
// - Pictures. A control change, made here or reported by a frame, forgets the picture input aimed at. Input is
//   offered again only once a frame accepted after it has decoded, even when its bytes are the same. A gesture is
//   sent only if the picture identity (epoch and size) it began on is unchanged when the finger lifts.
// - Input. Taps and keys go to the phone one at a time, in the order you made them, for the open phone only. A
//   switch of phone, a close, a new picture identity or the end of your control drops what is queued.
//
// The live picture (#562). Every frame request asks for a stream; a ready reply may answer frame:{stream:true, width,
// height, epoch, stream_id} instead of the picture's bytes. Such a frame is drawn by the bundled noVNC, read-only, from
// the same-origin /ws/phone of this view and lifetime, fitted inside the screen. One RFB connection serves one stream_id
// of the view's lifetime at one route and size: a takeover, a give back or a new epoch keep it; a new stream_id,
// lifetime, route or size, a switch, a close, Stop, a picture it cannot draw, a first paint that never comes and its own
// disconnect end it, and the status poll opens the next one after a bounded wait. A lifetime whose streams keep failing
// asks for still pictures (stream:false) until the next lifetime.
// The controller ends each full picture with the desktop name phone:<stream_id>:<epoch> (the epoch is an opaque token:
// only equality means anything). Once noVNC has drawn that update and the frames report the same token, the view tells
// the controller (action paint), and input is offered while the frame's stream_id and epoch, the latest drawn marker
// and the controller's answer agree. On the VNC route a press is sent as it happens with its own press_id
// and the epoch it began at: down, at most one move on its way (the newest wins), then up, one press after another; a new
// epoch, route, focus or control ends it with a cancel, never a replay. Taps and the buttons keep the still picture's
// rules, and a frame with bytes (the controller's fallback, or a one-shot Sharpen) is drawn as before.
//
// Picture quality (#562), phone only. Selecting phone renders LQ/MQ/HQ preset buttons independently of route,
// picture or enrollment (never on dev phone), reads the saved preference and version with action quality, and writes
// explicit clicks with versioned compare-and-set (action set_quality, expected_version). At most one save request is
// in flight per page, with no optimistic press, queue or automatic retry on 409; a 409 reloads the current server
// preference. Effective quality is kept only internally for Sharpen, with no live effective-size display. Sharpen is
// one still where the effective VNC quality is LQ or MQ (vnc_effective_quality, or else the legacy vnc_profile saver as
// LQ), capturing enrollment and source ownership so a held stale reply or error cannot render, expose input or delay
// re-registration. A current stale-view enrollment gets one bounded refresh opportunity independent of ordinary
// route/control retries, with authority withheld until a matching current refresh confirms. Pending prior Fold failure
// attribution resolves only on positive authenticated same-incarnation evidence (never a frameless rotating reply) and
// is discarded on a positively different incarnation or a retired selection.

import { api, chinaClock, el as node, tipAddsInfo } from './common.js';
import { phoneDevice, phonePath, pushPath } from './routes.js';
import { mountPhoneLink } from './om-phone-link.js';
import { controlCountdown, mountControlHint, startPresence } from './presence.js';

const POLL_MS = 1000;          // between frames while the phone is ready
const WAIT_MS = 2000;          // while it starts, is offline, or after a failed reply
const AFTER_INPUT_MS = 250;    // a fresh frame soon after an input or a control change, so the result shows
const REFUSED_RETRY_MS = 15000;
const TAP_SLOP = 10;           // CSS pixels a press may move and still be a tap
const COVER_QUERY = '(max-width: 599px)';
const TAP_LIMIT_MS = 15000;
const STREAM_TRIES = 3;        // streams of one lifetime that may fail before it asks for still pictures
const PAINT_TIMEOUT_MS = 9000; // stall bound: no framebuffer image payload progress within this window ends the stream
const PAINT_MAX_MS = 30000;    // hard cap for an expected full picture even while image payload bytes keep arriving
const PAINT_ACK_TIMEOUT_MS = 5000; // bound for an in-flight paint acknowledgement after the picture is drawn
const POINTER_TIMEOUT_MS = 5000; // the longest a press's request may take before it counts as unanswered
const IMAGE_ENCODINGS = new Set([0, 1, 2, 5, 6, 7, 16, 21, 50, -260]);
const STREAM_ID = /^[0-9a-f]{16}$/;
const INCARNATION = /^[0-9a-f]{16}$/;
const MARKER = /^phone:([0-9a-f]{16}):(0|[1-9][0-9]{0,15})$/;
const RELEASE_MARKER = /^phone-release:([0-9a-f]{16}):(0|[1-9][0-9]{0,15}):([1-9][0-9]{0,15})$/;
const STREAM_WAIT = 'Connecting the live picture…';
const STREAM_LOST = 'The live picture stopped. It is tried again in a moment.';
const FOLD_PHONE = 'phone';
const QUALITIES = { lq: 'Low quality', mq: 'Medium quality', hq: 'High quality' };

// The toggle shows the state and does the next step (v13): Agents takes control, You gives it back, Stopped resumes.
export const TOGGLE = {
    agents: { word: 'Agents', next: 'Take control', action: 'takeover', tone: 'info', icon: 'agents' },
    owner: { word: 'You', next: 'Give back to the agents', action: 'resume', tone: 'warning', icon: 'hand' },
    stopped: { word: 'Stopped', next: 'Resume agents', action: 'resume', tone: 'danger', icon: 'play' },
};

const ICONS = {
    agents: 'agents', hand: 'hand', play: 'play', stop: 'stop', sharp: 'sharp',
    back: 'pback', home: 'phome', recents: 'precents', rotate: 'refresh', keys: 'kbd', phone: 'phone',
};

const PRIMARY_KEYS = [
    ['⇱', 'Home', 'Line start', 'move_home'], ['⇲', 'End', 'Line end', 'move_end'],
    ['←', 'ArrowLeft', 'Left', 'dpad_left'], ['→', 'ArrowRight', 'Right', 'dpad_right'],
    ['⌫', 'Backspace', 'Backspace', 'backspace'], ['⏎', 'Enter', 'Enter', 'return'],
];
const EXTRA_KEYS = [
    ['Esc', 'Escape', 'Escape', 'escape'], ['Tab', 'Tab', 'Tab', 'tab'],
    ['↑', 'ArrowUp', 'Up', 'dpad_up'], ['↓', 'ArrowDown', 'Down', 'dpad_down'],
    ['PgUp', 'PageUp', 'Page up', 'page_up'], ['PgDn', 'PageDown', 'Page down', 'page_down'],
    ['⌦', 'Delete', 'Delete forward', 'forward_del'],
];
const FIELD_KEYS = [...PRIMARY_KEYS, ...EXTRA_KEYS];
const EDITS_DRAFT = new Set(['Backspace', 'Delete', 'ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown', 'Home', 'End']);
const NOTES = {
    ascii: 'Only printable characters from a US keyboard can be sent here. Your draft is kept.',
    long: 'Up to 4,000 characters go at once. Shorten your draft to send it.',
    percent: "This text has %s, which the phone's input would turn into a space. Type those two characters with the keyboard.",
    wait: 'Your text is kept. Press Enter once the phone’s screen shows again.',
    unsent: 'Your draft is kept. The phone received no text from this attempt.',
    unknown: 'This may not have reached the phone. Check its screen before sending the draft again.',
};
const PRE_WRITE_REFUSALS = new Set(['invalid', 'forbidden', 'owner_control', 'phone_unavailable', 'stale_view',
    'phone_text_unsupported', 'phone_text_unsent']);
const KEPT_ORIENTATION = 'The phone kept its orientation. The app on screen may hold it.';

function draftProblem(text) {
    if (text.includes('%s')) { return NOTES.percent; }
    if (/[^\x20-\x7e]/.test(text)) { return NOTES.ascii; }
    return text.length > 4000 ? NOTES.long : '';
}

// A point on the page to the phone's own pixel, through the screenshot drawn with object-fit: contain inside `box`
// (a DOMRect-like {left, top, width, height}). Null outside the picture or without a frame.
export function mapPoint(clientX, clientY, box, frameWidth, frameHeight) {
    if (!box || !(frameWidth > 0) || !(frameHeight > 0) || !(box.width > 0) || !(box.height > 0)) { return null; }
    const scale = Math.min(box.width / frameWidth, box.height / frameHeight);
    const left = box.left + (box.width - frameWidth * scale) / 2, top = box.top + (box.height - frameHeight * scale) / 2;
    const x = (clientX - left) / scale, y = (clientY - top) / scale;
    const slack = 1e-6 * Math.max(frameWidth, frameHeight);   // a point on the picture's last edge, after rounding
    if (x < -slack || y < -slack || x > frameWidth + slack || y > frameHeight + slack) { return null; }
    const clamp = (v, max) => Math.max(0, Math.min(max - 1, Math.floor(v)));
    return { x: clamp(x, frameWidth), y: clamp(y, frameHeight) };
}

// One continuous press on the live picture. send(state, x, y) carries down, then the newest move once the previous request
// has answered, then up or cancel, one request at a time. It begins only once `after` (the previous press's settlement)
// has resolved, so presses never interleave. An up replaces a move not yet sent; a cancel replaces a move or an up not
// yet sent, even after the finger lifted, and a press whose down was never sent sends nothing. A refused or lost request
// ends the press with one best-effort cancel (a down or up whose answer was lost may have reached the phone); onFail
// hears of it, and onUnconfirmed too when that cancel (or a failed cancel itself) leaves the phone's side unknown.
// `settled` resolves once nothing more of it can be sent.
export function pointerGesture(send, x, y, { after = null, onFail = () => {}, onUnconfirmed = () => {} } = {}) {
    let over = false, sent = null, down = { state: 'down', x, y }, move = null, end = null, wake = null, settle;
    const settled = new Promise((resolve) => { settle = resolve; });
    const poke = () => { const w = wake; wake = null; w?.(); };
    async function run() {
        try { if (after) { await after; } } catch (e) { /* the previous press has settled either way */ }
        while (!over) {
            const item = down || end || move;
            if (!item) { await new Promise((resolve) => { wake = resolve; }); continue; }
            if (item === down) { down = null; } else if (item === end) { end = null; over = true; } else { move = null; }
            sent = item;
            try {
                await send(item.state, item.x, item.y);
            } catch (e) {
                over = true; move = null; end = null;
                let confirmed = false;
                if (item.state !== 'cancel') {
                    try { await send('cancel', item.x, item.y); confirmed = true; } catch (err) { /* best effort */ }
                }
                onFail(e);
                if (!confirmed) { onUnconfirmed(e); }
            }
        }
        settle();
    }
    const press = {
        settled,
        get ended() { return over || end !== null; },
        move(mx, my) {
            if (press.ended) { return; }
            const at = move || sent || down;
            if (at && at.x === mx && at.y === my) { return; }
            move = { state: 'move', x: mx, y: my };
            poke();
        },
        up(ux, uy) { if (!press.ended) { move = null; end = { state: 'up', x: ux, y: uy }; poke(); } },
        cancel() {
            if (over) { return; }
            if (!sent) { over = true; down = null; move = null; end = null; poke(); return; }
            move = null; end = { state: 'cancel', x: sent.x, y: sent.y };
            poke();
        },
    };
    run();
    return press;
}

function pressId() {
    const bytes = new Uint8Array(8);
    globalThis.crypto.getRandomValues(bytes);
    return [...bytes].map((b) => b.toString(16).padStart(2, '0')).join('');
}

function defaultRequest(body, signal, keepalive = false) {
    // Fetch inherits keepalive from the Request while api supplies the authenticated POST options.
    if (keepalive) return api('POST', new Request('/api/phone', { keepalive: true }), body);
    return api('POST', '/api/phone', body, signal);
}

function icon(name, size = 'ic-sm') {
    return window.CESite.nodes(window.CEUI.ic(ICONS[name], size)).firstElementChild;
}

function errorText(e) {
    const code = (e && (e.code || e.message)) || 'unreachable';
    if (e?.status === 400 || e?.status === 409) {
        return (e.refusalMessage || 'The phone refused the request.') + ' (' + code + ')';
    }
    return 'The phone did not answer (' + code + ').';
}

export function mountPhoneView(root, options = {}) {
    const request = options.request || defaultRequest;
    const pollMs = options.pollMs || POLL_MS, waitMs = options.waitMs || WAIT_MS;
    const afterInputMs = options.afterInputMs || AFTER_INPUT_MS;
    const refusedRetryMs = options.refusedRetryMs || REFUSED_RETRY_MS;
    const paintTimeoutMs = options.paintTimeoutMs || PAINT_TIMEOUT_MS;
    const paintMaxMs = Math.max(paintTimeoutMs, options.paintMaxMs || PAINT_MAX_MS);
    const paintAckTimeoutMs = options.paintAckTimeoutMs || PAINT_ACK_TIMEOUT_MS;
    const pointerTimeoutMs = options.pointerTimeoutMs || POINTER_TIMEOUT_MS;
    const controlsMount = options.controlsMount || null;
    const doc = root.ownerDocument;
    const view = globalThis.crypto.randomUUID().replaceAll('-', '');
    const cover = matchMedia(COVER_QUERY);

    // ---------- state ----------
    let opened = false;
    let generation = 0;        // bumped on close and on a switch: older replies are dropped
    let revision = 0;          // bumped when a control change starts and when it settles
    let timer = null;
    let inflight = null;       // the generation of the frame request in flight
    let frameAbort = null;
    let retriedRefusal = false;
    let refreshFrame = true;   // the first accepted picture of an open Phone view has its own input token
    let selectTransport = false; // the first request after a deliberate app or route selection may switch transport
    let phones = null;         // null until listed
    let selected = null;
    let requestedDevice = options.device;
    let appRoute = null;
    let choosingApp = false;
    let mode = null;           // agents | owner | stopped, from the controller
    let version = null;        // the selected phone's control version (its Control epoch), from the controller
    let status = null;         // starting | ready | rotating | offline
    let route = null;          // adb | vnc, from the controller
    let vncProfile = null;
    let activeSharp = null;    // captured enrollment/source ownership for one in-flight Sharpen request
    let effectiveQuality = null; // internal Fold VNC effective quality for Sharpen only
    let qualityPref = null;    // {phone, quality, version, epoch, incarnation} confirmed Fold quality preference
    let qualityReadToken = 0;  // bumped to discard stale preference reads
    let qualityReadAbort = null;
    let qualityRetryTimer = null;
    let qualitySaving = null;  // at most one save request in flight per page
    let qualityReloading = false; // true after a 409 conflict or refusal until the authoritative readback settles
    let qualityReadbackPending = false; // coalesced authoritative readback deferred until in-flight quality op settles
    let lastQualitySave = null; // latest accepted Fold quality CAS in this generation/enrollment/incarnation
    let frameAsks = 0;         // frames asked for so far
    let enrollmentSeq = 0;     // bumped when stale_view invalidates enrollment or on restart
    let enrollmentUnconfirmed = false; // true after current stale_view until a matching current refresh confirms
    let retriedStaleView = false;      // one bounded refresh retry independent of ordinary conflict retriedRefusal
    let reconnectGeneration = null;  // lifetime of the pending first frame after Reconnect screen
    let controllerIncarnation = null;  // latest positively confirmed Fold VNC controller incarnation
    let qualityLineageEpoch = 0;       // bumped on VNC retirement, replacement or enrollment invalidation
    let foldVncSeen = false;           // positive VNC route evidence survives frameless replies and poll failures
    let pendingFoldFailure = null;     // {stream, after, incarnation, count, streak}: bounded ordinary Fold failure debt
    let plannedPreset = null;          // {save, g, phone, scopeKey, enrollment, incarnation, settled, version, candidate, proof}
    let priorPlannedPreset = null;     // at most one settled predecessor awaiting its own exact proof across a newer CAS
    let frame = null;          // {width, height, epoch, key} of the controller's current frame
    let shown = null;          // the frame whose picture has decoded since it was accepted (input waits for it)
    let source = null;         // the img's current src
    let sight = 0;             // bumped whenever the picture input aims at is forgotten: older decodes no longer count
    let frameSight = null;     // the sight at which the current picture was accepted
    let gesture = null;
    let pending = 0;           // control changes on their way
    let stopping = 0;          // of which Stops
    let lastControl = 0;       // the latest control change: only its reply or refusal shows
    let queue = null;          // {generation, phone, items, running, dead}: input for the open phone, in order
    let presence = null;
    let presencePhone = null;
    let presenceStatus = null;
    let cueTimer = null;
    let rotation = null;       // the running Rotate and whether it has acknowledged
    let turnNote = '';
    let keysOn = false;
    let composing = false;
    let sending = null;        // the active draft, held in the field while queued or on its way
    const drafts = new Map();  // phone -> the draft and note kept when switching phones
    let stream = null;         // the live picture's RFB: {key, id, width, height, generation, host, rfb, shown, marker, acked}
    let streamWait = null;     // {key, route, failures, at}: after a stream of that key ended, when the next one may open
    let streamStreak = 0;      // bumped on each matching paint ACK (and lifetime/incarnation/route budget reset)
    let streamLost = { generation: 0, route: null, count: 0 };  // streams of this lifetime that ended before a paint was acknowledged
    const presses = new Set(); // presses not yet settled: a lifecycle end cancels each, even after the finger lifted
    let lastPress = null;      // the newest press's settlement: the next press begins after it
    let stillLifetime = 0;     // a lifetime whose streams kept failing: it asks for stream:false; the next may stream again
    let stillRoute = null;     // route that exhausted STREAM_TRIES, so VNC-to-ADB clears only prior Fold VNC budget
    let seenMode = null;       // the mode the last render saw: a move into Stopped ends the stream
    let notice = '';           // the latest frame's vnc_notice
    let watchOnly = false;
    let pendingTap = null;
    let tapSeq = 0;
    let connectedAt = null;
    let agentLabel = '';

    // ---------- markup ----------
    let title = root.querySelector('#phone-title');
    if (!title) { title = node('h1', { id: 'phone-title' }); }
    const intro = node('p', { class: 'text-muted phone-intro', text: '' });
    root.replaceChildren();
    root.tabIndex = -1;
    root.dataset.phoneMounted = 'true';
    title.className = 'phone-title';

    const picker = node('div', { class: 'phone-picker', role: 'group', 'aria-label': 'Choose a phone' });
    const devices = node('div', { class: 'seg phone-devices', role: 'radiogroup', 'aria-label': 'Device' });
    const platform = node('dd');
    const phoneName = node('span');
    const phoneChip = node('button', { type: 'button', class: 'btn ghost phone-chip',
        popovertarget: 'phone-picker-menu', 'aria-expanded': 'false' },
        window.CESite.nodes(window.CEUI.ic('phone', 'ic-sm')), phoneName,
        window.CESite.nodes(window.CEUI.ic('down', 'ic-xs')));
    const menu = node('div', { class: 'phone-picker-menu', id: 'phone-picker-menu',
        popover: 'auto', role: 'group', 'aria-label': 'Phones and apps' }, picker);
    menu.addEventListener('toggle', event => phoneChip.setAttribute('aria-expanded', String(event.newState === 'open')));
    const pickSpacer = node('div', { class: 'sub-spacer phone-pick-spacer' });
    const pick = node('div', { class: 'sub-bar phone-pick' }, phoneChip, menu, pickSpacer);
    const packageInput = node('input', { class: 'inp', type: 'text', autocomplete: 'off', id: 'phone-package',
        autocapitalize: 'off', spellcheck: 'false', placeholder: 'com.tencent.mm', required: true });
    const selectApp = node('button', { type: 'submit', class: 'btn', text: 'Open' });
    const routeSwitch = node('select', { class: 'inp', 'aria-label': 'App route' });
    const routeField = node('span', { hidden: true }, routeSwitch);
    const openApp = node('button', { type: 'button', class: 'btn', text: 'Launch app', hidden: true, disabled: true });
    const appPicker = node('form', { class: 'phone-app-picker', hidden: true },
        node('div', { class: 'code-row phone-app-field' },
            node('label', { class: 'fld', for: 'phone-package' }, node('span', { text: 'Android app package' }), packageInput),
            selectApp), routeField, openApp);

    const message = node('p', { class: 'phone-message text-muted', role: 'status', 'aria-live': 'polite' });
    const retry = node('button', { type: 'button', class: 'btn phone-retry', text: 'Try again', hidden: true });
    const img = node('img', { class: 'phone-frame', alt: '', draggable: 'false', hidden: true });
    const screen = node('div', { class: 'phone-screen', role: 'img', 'aria-label': 'The phone’s screen', tabindex: '-1' }, img);
    const clearControlHint = mountControlHint(screen, event => opened && !watchOnly
        && mode === 'agents' && status === 'ready' && frame && shown?.key === frame.key
        && mapPoint(event.clientX, event.clientY, frameBox(), frame.width, frame.height));
    const cue = node('p', { class: 'phone-control-cue text-muted', role: 'status', hidden: true });
    const stage = node('div', { class: 'ph-canvas-wrap phone-stage' }, screen, cue,
        node('div', { class: 'phone-notice' }, message, retry));

    // The control actions stay in the top bar. The five keys stay below the picture.
    const toggle = node('button', { type: 'button', class: 'btn phone-toggle', 'data-tone': 'info', disabled: true });
    const toggleIcon = node('span', { class: 'phone-toggle-icon' });
    const toggleShort = node('span', { class: 'l-short' });
    const toggleLong = node('span', { class: 'l-long' });
    const toggleWord = node('span', { class: 'phone-toggle-word utb-ctl-txt' }, toggleLong, toggleShort);
    const toggleTime = node('span', { hidden: true });
    toggle.append(toggleIcon, toggleWord, toggleTime);
    const stop = node('button', { type: 'button', class: 'btn danger utb-stop phone-stop', disabled: true }, icon('stop'), node('span', { text: 'Stop' }));
    const inputButton = (name, label) => node('button', { type: 'button', class: 'phone-tool',
        'data-phone-tool': name, 'aria-label': label, title: label, disabled: true },
    icon(name, ''), node('span', { class: 'lbl phone-caption', 'aria-hidden': 'true', text: label }));
    const tools = { back: inputButton('back', 'Back'), home: inputButton('home', 'Home'), recents: inputButton('recents', 'Recents'),
        rotate: inputButton('rotate', 'Rotate'), keys: inputButton('keys', 'Keys') };
    tools.keys.setAttribute('aria-pressed', 'false');
    const qualityGroup = node('div', { class: 'seg phone-quality', role: 'group', 'aria-label': 'Fold picture quality', hidden: true });
    const qualityButtons = Object.entries(QUALITIES).map(([value, label]) => {
        const button = node('button', { type: 'button', class: 'phone-quality-option',
            'data-quality': value, 'aria-pressed': 'false', title: label, 'aria-label': label, text: value.toUpperCase() });
        button.addEventListener('click', () => saveQuality(value));
        return button;
    });
    qualityGroup.append(...qualityButtons);
    const sharpenName = 'Sharpen: one sharp still picture';
    const sharpen = node('button', { type: 'button', class: 'btn ghost ibtn phone-sharpen',
        title: sharpenName, 'aria-label': sharpenName, hidden: true }, window.CESite.nodes(window.CEUI.ic('sharp', 'ic-sm')));
    const reconnect = node('button', { type: 'button', class: 'btn phone-reconnect',
        text: 'Reconnect screen', hidden: true, disabled: true });
    const profileControls = node('div', { class: 'phone-profiles', role: 'group',
        'aria-label': 'Fold picture', hidden: true }, qualityGroup, sharpen);
    const controlMore = node('button', { type: 'button', class: 'btn utb-ctl-dd phone-control-more', 'aria-label': 'Phone control options',
        'aria-expanded': 'false', popovertarget: 'phone-control-menu' }, window.CESite.nodes(window.CEUI.ic('down', 'ic-xs')));
    const menuWatch = node('button', { type: 'button', class: 'btn phone-watch', text: 'Watch only', 'aria-pressed': 'false' });
    const controlMenu = node('div', { id: 'phone-control-menu', class: 'phone-control-menu', popover: 'auto' }, menuWatch, reconnect);
    controlMenu.addEventListener('toggle', event => controlMore.setAttribute('aria-expanded', String(event.newState === 'open')));
    const controls = node('div', { class: 'phone-controls', role: 'group', 'aria-label': 'Phone controls', hidden: true },
        node('span', { class: 'split' }, toggle, controlMore, controlMenu), options.stopMount ? null : stop);
    options.stopMount?.replaceWith(stop);
    const keyTools = node('div', { class: 'ph-dock phone-dock', role: 'toolbar', 'aria-label': 'Phone keys', hidden: true },
        ...Object.values(tools));
    const takeover = node('button', { type: 'button', class: 'btn pri phone-takeover' }, icon('hand'), node('span'));
    const watch = node('button', { type: 'button', class: 'btn phone-watch', text: 'Watch only', 'aria-pressed': 'false' });
    const sideControls = node('div', { class: 'drw-sec' },
        node('span', { class: 'eyebrow', text: 'Control' }),
        node('div', { class: 'ph-ctl-row' }, takeover, watch),
        node('span', { class: 'kit-note', text: 'The agent pauses while ' + (window.CEUI?.deployment?.owner || 'owner') + ' holds the phone.' }));
    const sideDevices = node('div', { class: 'drw-sec' }, node('span', { class: 'eyebrow', text: 'Device' }),
        devices, node('dl', { class: 'kv-grid' }, node('dt', { text: 'Android' }), platform));
    const linkSection = node('div', { class: 'drw-sec', hidden: true }, node('span', { class: 'eyebrow', text: 'Link' }));
    const appSection = node('div', { class: 'drw-sec', hidden: true }, node('span', { class: 'eyebrow', text: 'App' }));
    const side = node('aside', { class: 'ph-side', 'aria-label': 'Phone controls' }, sideControls, sideDevices, linkSection, appSection);
    const linkRow = node('div', { class: 'lat-strip-row phone-link-row', hidden: true });

    const keyNote = node('p', { class: 'phone-keys-note', id: 'phone-keys-note', role: 'status', hidden: true });
    const keyField = node('input', { type: 'text', class: 'inp phone-keys-input', autocomplete: 'off',
        autocapitalize: 'off', autocorrect: 'off', spellcheck: 'false', enterkeyhint: 'send', 'aria-label': 'Text to type on the phone',
        'aria-describedby': 'phone-keys-note', placeholder: 'Type or paste, then press Enter' });
    const keyButton = ([label, , name, key]) => node('button', { type: 'button',
        class: 'btn phone-key', 'aria-label': name,
        ...(name.trim().toLowerCase() !== label.trim().toLowerCase() ? { title: name } : {}),
        'data-key': key, text: label });
    const primaryKeys = PRIMARY_KEYS.map(keyButton), extraKeys = EXTRA_KEYS.map(keyButton);
    const keyButtons = [...primaryKeys, ...extraKeys];
    const keyRow = node('div', { class: 'phone-key-row', role: 'group', 'aria-label': 'Phone keys' }, ...primaryKeys);
    const moreKeys = node('button', { type: 'button', class: 'btn phone-more-keys', text: 'More keys',
        popovertarget: 'phone-extra-keys' });
    const keyMenu = node('div', { id: 'phone-extra-keys', class: 'phone-key-menu', popover: 'auto',
        role: 'group', 'aria-label': 'More phone keys' });
    const keysBar = node('div', { class: 'phone-keys', hidden: true },
        keyNote, node('div', { class: 'text-field phone-keys-field' }, keyField), moreKeys, keyMenu, keyRow);
    const empty = node('div', { class: 'phone-empty', hidden: true }, intro);
    pick.append(profileControls);
    (controlsMount || pick).append(controls);
    const stageColumn = node('div', { class: 'ph-stage phone-column' }, stage, keysBar, keyTools, linkRow);
    const split = node('div', { class: 'ph-split phone-split' }, stageColumn, side);
    root.append(title, pick, split, empty);
    const link = mountPhoneLink(linkSection, linkRow);

    // ---------- rendering ----------
    function pictureShown() { return !img.hidden || Boolean(stream?.shown); }
    function focusViewport() {
        if (doc.hasFocus()) { (pictureShown() ? screen : root).focus({ preventScroll: true }); }
    }

    function setDisabled(button, disabled) {
        if (opened && disabled && doc.activeElement === button) { focusViewport(); }
        button.disabled = disabled;
    }

    function setHidden(element, hidden) {
        if (opened && hidden && element.contains(doc.activeElement)) { focusViewport(); }
        element.hidden = hidden;
    }

    function setMessage(text, canRetry = false) {
        message.textContent = text || '';
        message.hidden = !text;
        if (!canRetry && doc.activeElement === retry) { focusViewport(); }
        retry.hidden = !canRetry;
        stage.dataset.notice = text ? 'true' : 'false';
    }

    function rememberDevice(name, replace = false) {
        if (options.onDevice?.(name, replace) === false) return false;
        requestedDevice = name;
        return true;
    }

    function renderPicker() {
        const list = phones || [];
        const buttons = compact => list.map((p, index) => {
            const active = p.name === selected;
            const b = node('button', { type: 'button', class: compact ? 'btn' : '',
                ...(compact ? { 'aria-pressed': String(active) } : {
                    role: 'radio', 'aria-checked': String(active), tabindex: active || (!selected && index === 0) ? '0' : '-1',
                }), 'data-phone-option': p.name, text: p.name },
                compact ? node('span', { class: 'phone-platform', text: p.platform || '' }) : null);
            b.addEventListener('click', event => {
                menu.hidePopover();
                if (!rememberDevice(p.name)) return;
                choose(p.name);
                if (!compact && event.detail === 0) devices.querySelector('[aria-checked="true"]')?.focus();
                else focusViewport();
            });
            return b;
        });
        if (picker.contains(doc.activeElement) || devices.contains(doc.activeElement)) { focusViewport(); }
        picker.replaceChildren(...buttons(true));
        devices.replaceChildren(...buttons(false));
        const current = list.find(p => p.name === selected);
        platform.textContent = current?.platform?.replace(/^Android +/i, '') || '—';
        phoneName.textContent = selected || 'Phone';
        phoneChip.dataset.phone = selected || '';
        screen.classList.toggle('ph-screen', selected === FOLD_PHONE);
        phoneChip.title = 'Phone: ' + [phoneName.textContent, current?.platform].filter(Boolean).join(', ') + '. Change phone or open an app';
        phoneChip.setAttribute('aria-label', phoneChip.title);
        const none = phones !== null && list.length === 0;
        root.dataset.phoneEmpty = String(none);
        title.textContent = none ? 'No phone connected' : 'Phone';
        title.classList.toggle('vh', !none);
        intro.textContent = none ? 'No phone is set up yet. Browser and Work are still available.' : '';
        empty.hidden = !none;
        pick.hidden = split.hidden = none;
        appPicker.hidden = appSection.hidden = !list.length;
        setHidden(controls, !selected);
        setHidden(stop, !selected);
        setHidden(keyTools, !selected);
        link.select(opened && selected === FOLD_PHONE);
    }

    function routeKey(target) { return target.phone + ' via ' + target.route.toUpperCase(); }

    function renderAppRoute() {
        setDisabled(selectApp, choosingApp);
        setDisabled(packageInput, choosingApp);
        setDisabled(routeSwitch, choosingApp || !appRoute);
        routeField.hidden = !appRoute;
        if (!appRoute) { return; }
        const choices = appRoute.choices.map((target) => node('option', { value: routeKey(target), text: routeKey(target) }));
        const current = routeKey(appRoute);
        if (!appRoute.available) { choices.unshift(node('option', { value: current, text: current + ' (unavailable)', disabled: true })); }
        routeSwitch.replaceChildren(...choices);
        routeSwitch.value = current;
    }

    function appScope() {
        return appRoute ? { package: appRoute.package, route_version: appRoute.route_version } : {};
    }

    function appScopeKey() {
        return appRoute ? appRoute.package + ':' + appRoute.route_version : '';
    }

    function canReconnect() {
        return opened && selected === FOLD_PHONE && !choosingApp && !qualitySaving && reconnectGeneration === null;
    }

    function syncPhoneTitles() {
        for (const button of Object.values(tools)) {
            const label = button.getAttribute('aria-label') || '';
            if (tipAddsInfo(button, label)) { button.title = label; } else { button.removeAttribute('title'); }
        }
    }

    function renderControls() {
        const look = TOGGLE[mode] || TOGGLE.agents;
        toggle.dataset.tone = look.tone;
        toggle.dataset.mode = mode || 'unknown';
        if (toggleIcon.dataset.icon !== look.icon) {
            toggleIcon.replaceChildren(look.icon === 'agents'
                ? window.CESite.nodes(window.CEUI.sg('working')) : icon(look.icon));
            toggleIcon.dataset.icon = look.icon;
        }
        toggleShort.textContent = mode === 'agents' ? 'agent in control' : mode ? look.word : 'Connecting';
        const scout = mode === 'agents' && agentLabel === 'Scout';
        const long = mode === 'agents' ? 'Agent in control' + (agentLabel ? ' · ' + agentLabel : '')
            : toggleShort.textContent;
        if (scout) {
            if (!toggleLong.querySelector('.rm')) {
                toggleLong.replaceChildren('Agent in control · ', window.CESite.nodes(window.CEUI.rm('⌕')), ' Scout');
            }
        } else if (toggleLong.textContent !== long) {
            toggleLong.textContent = long;
        }
        setDisabled(toggle, !opened || !selected || !mode || pending > 0);
        takeover.lastElementChild.textContent = mode === 'agents' ? 'Take over' : look.next;
        setDisabled(takeover, toggle.disabled);
        setDisabled(watch, !selected);
        setDisabled(menuWatch, !selected);
        watch.setAttribute('aria-pressed', String(watchOnly));
        menuWatch.setAttribute('aria-pressed', String(watchOnly));
        const stopLabel = 'Stop agents on ' + (selected || 'the phone');
        stop.setAttribute('aria-label', stopLabel);
        stop.title = stopLabel;
        // Stop needs only a selected phone: not its first picture, a known mode, or the end of another change.
        setDisabled(stop, !opened || !selected || mode === 'stopped' || stopping > 0);
        if (mode === 'stopped' && seenMode && seenMode !== 'stopped') { closeStream(); }
        seenMode = mode;
        const live = canInput();
        if (!live) { dropQueue(); endGesture(); cancelPresses(); }
        const adbApp = appRoute?.available && appRoute.route === 'adb';
        setDisabled(openApp, !live || route !== 'adb' || !adbApp);
        openApp.hidden = !adbApp;
        for (const [name, b] of Object.entries(tools)) {
            setDisabled(b, !live || ((name === 'rotate' || name === 'keys') && route !== 'adb'));
        }
        for (const b of keyButtons) { setDisabled(b, !live || route !== 'adb'); }
        if (keysOn && (!holdsControl() || route === 'vnc')) { setKeys(false); }
        const isFold = Boolean(opened && selected === FOLD_PHONE);
        const prefConfirmed = Boolean(isFold && !choosingApp && qualityPref && qualityPref.phone === selected);
        setHidden(qualityGroup, !isFold);
        for (const button of qualityButtons) {
            const value = button.dataset.quality;
            button.setAttribute('aria-pressed', String(prefConfirmed && qualityPref.quality === value));
            setDisabled(button, !prefConfirmed || Boolean(qualitySaving) || qualityReloading || qualityReadbackPending);
        }
        // Sharpen is one still at an effective Fold VNC LQ or MQ: at HQ the picture is already sharp, and a
        // compatibility fallback (no effective quality) cannot take it.
        const sharpenOffered = Boolean(opened && selected && !choosingApp && route === 'vnc'
            && ['lq', 'mq'].includes(effectiveQuality));
        setHidden(sharpen, !sharpenOffered);
        setDisabled(sharpen, !live || sharpen.hidden);
        setHidden(reconnect, !isFold);
        setDisabled(reconnect, !canReconnect());
        setHidden(profileControls, qualityGroup.hidden && sharpen.hidden);
        root.dataset.phoneMode = mode || 'unknown';
        root.dataset.phoneStatus = rotation ? 'rotating' : (status || 'unknown');
        screen.dataset.live = String(live);
        const connected = Boolean(status === 'ready' && pictureShown());
        connectedAt = connected ? connectedAt ?? Date.now() : null;
        link.picture(pictureShown() && status !== 'offline' && status !== 'refused',
            route === 'vnc' && Boolean(frame?.stream && stream?.route === 'vnc'));
        if (options.setStatus) {
            const detail = connected ? ' · connected since ' + chinaClock(connectedAt)
                : status === 'offline' ? ' · offline' : ' · connecting';
            const text = selected ? selected.slice(0, 80 - detail.length) + detail : 'Phone';
            options.setStatus(text, status === 'offline' ? 'danger' : connected ? 'ok' : 'warn');
        }
        syncPhoneTitles();
        renderCue();
    }

    function renderCue() {
        const sample = opened && mode === 'owner' && presenceStatus;
        const elapsed = sample ? performance.now() - sample.at : 0;
        const countdown = controlCountdown(sample?.presence || {}, elapsed);
        const text = countdown.text;
        const remaining = text || sample?.presence?.idle_countdown != null ? countdown.remaining : null;
        toggleTime.textContent = remaining === null ? '' : remaining + ' s';
        toggleTime.hidden = remaining === null;
        const look = TOGGLE[mode] || TOGGLE.agents;
        const label = [look.word, toggleTime.textContent].filter(Boolean).join(' ') + ': ' + look.next;
        toggle.setAttribute('aria-label', label);
        toggle.title = label;
        if (cue.textContent !== text) { cue.textContent = text; }
        cue.hidden = !text;
    }

    function detachPresence() {
        const previous = presence;
        presence = null;
        presencePhone = null;
        clearInterval(cueTimer); cueTimer = null;
        presenceStatus = null;
        previous?.stop();
    }

    function attachPresence() {
        if (presence && selected === presencePhone) { return; }
        detachPresence();
        if (!opened || !selected) { return; }
        const phone = selected;
        const connection = startPresence((ready) => {
            if (presence !== connection || !opened) { return; }
            if (!ready) { presenceStatus = null; forget(); }
            renderControls();
        }, () => {}, {
            path: '/ws/presence?phone=' + encodeURIComponent(phone),
            onChange: () => {
                if (presence !== connection || !opened) { return; }
                releaseSharp();
                revision += 1;
                forget();
                renderControls();
                schedule(generation, afterInputMs);
            },
            onStatus: (next) => {
                if (presence !== connection || !opened || !Number.isInteger(next.epoch) || next.epoch < version) { return; }
                if (next.epoch !== version || next.mode !== mode) {
                    releaseSharp();
                    version = next.epoch;
                    mode = next.mode;
                    revision += 1;
                    forget();
                    schedule(generation, afterInputMs);
                }
                presenceStatus = { presence: next.presence, at: performance.now() };
                renderControls();
            },
        });
        presence = connection;
        presencePhone = phone;
        cueTimer = setInterval(renderCue, 1000);
    }

    function frameKey(f) { return f.epoch + ':' + f.width + 'x' + f.height; }

    // The picture input aimed at is gone (a control change, a new identity, a switch): a gesture and what was queued
    // for it end, and input waits for a picture accepted from now on to decode.
    function forget() {
        pendingTap = null;
        sight += 1; endGesture(); cancelPresses(); shown = null; dropQueue();
        const s = stream;
        if (s && checkAckDeadline(s)) {
            clearAck(s, { abort: true });
            if (s.hardAt !== null) { expectPicture(s); }
        }
    }

    // A press on its way ends with a cancel; a tap or swipe not yet lifted is simply dropped.
    function endGesture() {
        const g = gesture;
        gesture = null;
        g?.press?.cancel();
    }
    function cancelPresses() { for (const press of presses) { press.cancel(); } }

    // The img's picture of the current frame has decoded, and nothing was forgotten since it was asked: input may aim at it.
    function confirm() {
        if (enrollmentUnconfirmed || !frame || !source || frameSight !== sight) { return; }
        const at = sight, g = generation, key = frame.key, src = source;
        img.decode().then(() => {
            if (enrollmentUnconfirmed || at !== sight || g !== generation || shown || !frame || frame.stream || frame.key !== key || source !== src
                || img.getAttribute('src') !== src || !(img.naturalWidth > 0)) { return; }
            shown = frame;
            renderControls();
        }, () => { /* replaced by a newer picture, or it did not decode */ });
    }

    function renderFrame(f, reply = null, askedAt = frameAsks) {
        if (f && f.stream === true && Number.isSafeInteger(f.width) && Number.isSafeInteger(f.height)
            && f.width > 0 && f.height > 0 && Number.isSafeInteger(f.epoch) && STREAM_ID.test(f.stream_id || '')) {
            renderStream(f, reply, askedAt); return;
        }
        closeStream();
        if (!f || !f.data || !(f.width > 0) || !(f.height > 0)) {
            forget();
            if (opened && screen.contains(doc.activeElement)) { root.focus({ preventScroll: true }); }
            frame = null; source = null; img.hidden = true; img.removeAttribute('src');
            return;
        }
        const next = { width: f.width, height: f.height, epoch: f.epoch };
        next.key = frameKey(next);
        if (!frame || frame.key !== next.key) { forget(); }
        frame = next;
        frameSight = sight;
        if (shown && shown.key === next.key) { shown = next; }
        const mime = f.mime === 'image/jpeg' ? 'image/jpeg' : 'image/png';
        const src = 'data:' + mime + ';base64,' + f.data;
        if (src !== source) {
            source = src;
            img.src = src;
        }
        img.hidden = false;
        if (!shown) { confirm(); }
    }

    // ---------- the live picture (#562) ----------
    function streamKey(f) { return generation + ':' + route + ':' + f.width + 'x' + f.height + ':' + f.stream_id; }

    // The frame's stream_id and epoch, the latest drawn marker and the controller's acknowledgement of it agree.
    function streamReady() {
        const s = stream;
        return Boolean(!enrollmentUnconfirmed && s && s.shown && s.marker && frame?.stream && frame.stream_id === s.id
            && s.marker.epoch === frame.epoch && s.acked === s.marker.seq);
    }

    // A stream frame: the RFB of this lifetime, route, size and stream_id draws it.
    function renderStream(f, reply = null, askedAt = frameAsks) {
        const next = { width: f.width, height: f.height, epoch: f.epoch, stream: true, stream_id: f.stream_id };
        next.key = frameKey(next) + ':' + f.stream_id;
        if (!frame || !frame.stream || frame.key !== next.key) { forget(); }
        frame = next;
        frameSight = sight;
        const key = streamKey(next);
        if (stream && stream.key !== key) {
            const prev = stream;
            if (!prev.acked && prev.route === 'vnc' && prev.incarnation !== null && next.stream_id !== prev.id) {
                const replyInc = readIncarnation(reply);
                if (replyInc === prev.incarnation) {
                    const priorProof = priorPlannedPreset && !priorPlannedPreset.candidate
                        && plannedMatchesStream(priorPlannedPreset, prev)
                        ? validStreamProof(reply, prev) : null;
                    if (priorProof && priorPlannedPreset.settled && priorProof.appliedRevision === priorPlannedPreset.version) {
                        priorPlannedPreset = null;
                    } else {
                        if (priorPlannedPreset && !priorPlannedPreset.candidate) { priorPlannedPreset = null; }
                        const proof = plannedPreset && !plannedPreset.candidate && plannedMatchesStream(plannedPreset, prev)
                            ? validStreamProof(reply, prev) : null;
                        if (proof) {
                            if (plannedPreset.settled) {
                                const matched = proof.appliedRevision === plannedPreset.version;
                                plannedPreset = null;
                                if (!matched) { streamFailed(prev); }
                            } else {
                                plannedPreset.candidate = { stream: prev, after: askedAt, incarnation: prev.incarnation, streak: streamStreak };
                                plannedPreset.proof = proof;
                            }
                        } else {
                            streamFailed(prev);
                        }
                    }
                }
            }
            closeStream({ reopening: true });
        }
        if (!stream && opened && stillLifetime !== generation
            && (!streamWait || streamWait.key !== key || performance.now() >= streamWait.at)) { openStream(next, key); }
        if (streamReady()) { shown = next; }
        else if (stream) {
            expectPicture(stream);
            if (stream) { acknowledge(stream); }
        }
    }

    function clearAck(s, { abort = false } = {}) {
        const ack = s.ack;
        if (!ack) { return; }
        s.ack = null;
        clearTimeout(ack.timer);
        if (abort) { ack.abort.abort(); }
    }

    function schedulePictureDeadline(s) {
        clearTimeout(s.deadline);
        s.deadline = null;
        if (stream !== s || streamReady() || s.ack || s.stallAt === null) { return; }
        const now = performance.now();
        if (checkPictureDeadline(s, now)) {
            s.deadline = setTimeout(() => schedulePictureDeadline(s), s.stallAt - now);
        }
    }

    function checkPictureDeadline(s, now = performance.now()) {
        // stallAt is always capped at hardAt. A matching ACK can finish after either expires.
        if (s.stallAt === null || now < s.stallAt) { return true; }
        if (!s.ack) { streamEnded(s); }
        return false;
    }

    // Check before retiring an ACK on a live stream, even when its timeout callback is still queued.
    function checkAckDeadline(s, now = performance.now()) {
        if (!s.ack || now < s.ack.at) { return true; }
        streamEnded(s);
        return false;
    }

    // A full picture is expected (an opened RFB, a new epoch, a source reset): framebuffer image payload progress extends
    // the stall window up to paintMaxMs, and an in-flight matching paint ACK is bounded by paintAckTimeoutMs instead of
    // being cut off by the picture deadline. Only a valid acknowledgement of the current epoch, or the stream's end,
    // clears the hard cap.
    function expectPicture(s) {
        const now = performance.now();
        if (!checkAckDeadline(s, now)) { return; }
        if (s.hardAt === null) {
            s.hardAt = now + paintMaxMs;
            s.stallAt = Math.min(now + paintTimeoutMs, s.hardAt);
        }
        if (!s.ack && checkPictureDeadline(s, now) && s.deadline === null) { schedulePictureDeadline(s); }
    }

    function noteImageProgress(s, receivedAt) {
        if (stream !== s || s.hardAt === null || streamReady()) { return; }
        if (!checkAckDeadline(s, receivedAt) || !checkPictureDeadline(s, receivedAt)) { return; }
        s.stallAt = Math.min(receivedAt + paintTimeoutMs, s.hardAt);
        schedulePictureDeadline(s);
    }

    function pictureArrived(s) {
        clearTimeout(s.deadline);
        s.deadline = null;
        s.stallAt = null;
        s.hardAt = null;
    }

    function compactImageProgress(head, avail, pos, key) {
        let len = 0;
        for (let i = 0; i < 3 && pos < head.length; i += 1) {
            const byte = head[pos++];
            len |= (i === 2 ? byte : byte & 0x7f) << (7 * i);
            if (i === 2 || !(byte & 0x80)) {
                return len > 0 ? { key: key + ':' + len, bytes: Math.min(avail - pos, len) } : null;
            }
        }
        return null;
    }

    // Counts received payload bytes belonging strictly to the active (or flush-queued) framebuffer image rectangle,
    // capped at that rectangle's declared payload size so metadata or trailing non-image bytes never count as progress.
    function bufferedImageProgress(r) {
        if (r._rfbConnectionState !== 'connected' || !(r._FBU?.rects > 0)) { return null; }
        const sock = r._sock;
        const avail = sock?.rQlen?.() ?? 0;
        const rects = r._FBU.rects;
        if (r._FBU.encoding !== null) {
            const enc = r._FBU.encoding, w = r._FBU.width, h = r._FBU.height;
            if (!IMAGE_ENCODINGS.has(enc) || !(w > 0) || !(h > 0)) { return null; }
            if (enc === -260 || enc === 7) {
                const dec = r._decoders?.[enc];
                const key = enc + ':' + rects + ':' + r._FBU.x + ',' + r._FBU.y + ':' + w + 'x' + h;
                if (dec?._len > 0) { return { key: key + ':' + dec._len, bytes: Math.min(avail, dec._len) }; }
                if (dec?._ctl !== 0x0a && dec?._ctl !== 0x09) { return null; }
                // noVNC waits for three bytes before reading even a one-byte compact length.
                return compactImageProgress(sock.rQpeekBytes(Math.min(avail, 3), false), avail, 0, key);
            }
            if (enc === 0) {
                const bpp = r._fbDepth === 8 ? 1 : 4;
                const total = w * h * bpp;
                const dec = r._decoders?.[0];
                const remLines = dec?._lines > 0 ? dec._lines : h;
                const done = (h - remLines) * w * bpp;
                const key = '0:' + rects + ':' + r._FBU.x + ',' + r._FBU.y + ':' + w + 'x' + h;
                return { key, bytes: Math.min(total, done + Math.min(avail, remLines * w * bpp)) };
            }
            return null;
        }
        if (!r._flushing || avail < 12) { return null; }
        const head = sock.rQpeekBytes(Math.min(avail, 16), false);
        const dv = new DataView(head.buffer, head.byteOffset, head.byteLength);
        const x = dv.getUint16(0), y = dv.getUint16(2), w = dv.getUint16(4), h = dv.getUint16(6), enc = dv.getInt32(8);
        if (!IMAGE_ENCODINGS.has(enc) || !(w > 0) || !(h > 0)) { return null; }
        if (enc === -260 || enc === 7) {
            if (avail < 14) { return null; }
            const ctl = head[12] >> 4;
            if (ctl !== 0x0a && ctl !== 0x09) { return null; }
            const key = enc + ':' + rects + ':' + x + ',' + y + ':' + w + 'x' + h;
            return compactImageProgress(head, avail, 13, key);
        }
        if (enc === 0) {
            const bpp = r._fbDepth === 8 ? 1 : 4;
            const total = w * h * bpp;
            const key = '0:' + rects + ':' + x + ',' + y + ':' + w + 'x' + h;
            return { key, bytes: Math.max(0, Math.min(avail - 12, total)) };
        }
        return null;
    }

    function openStream(f, key) {
        const host = node('div', { class: 'phone-stream', 'aria-hidden': 'true' });
        const s = { key, id: f.stream_id, width: f.width, height: f.height, generation, route, phone: selected,
            scopeKey: appScopeKey(), enrollment: enrollmentSeq, host, rfb: null, shown: false,
            arrived: 0, marker: null, refusedMarker: 0, acked: 0, ack: null, deadline: null, stallAt: null, hardAt: null,
            progress: null, fbuImage: false, fbuRelease: null, gone: false,
            incarnation: route === 'vnc' ? controllerIncarnation : null };
        stream = s;
        stage.dataset.stream = 'connecting';
        screen.append(host);
        expectPicture(s);   // a first paint that never comes counts as a failed stream
        import('../novnc/core/rfb.js').then(({ default: RFB }) => {
            if (stream !== s) { return; }
            const url = (location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host
                + '/ws/phone?view=' + view + '&lifetime=' + s.generation;
            const r = new RFB(host, url, { shared: true });
            s.rfb = r;
            r.viewOnly = true;
            r.resizeSession = false;
            r.clipViewport = false;
            r.scaleViewport = true;
            r.focusOnClick = false;
            r.showDotCursor = false;
            r.background = '';
            let receiving = false, receivedImage = false;
            const origHandleDataRect = r._handleDataRect.bind(r);
            r._handleDataRect = () => {
                const enc = r._FBU?.encoding, w = r._FBU?.width, h = r._FBU?.height;
                const ok = origHandleDataRect();
                if (ok && stream === s && IMAGE_ENCODINGS.has(enc) && w > 0 && h > 0) {
                    s.fbuImage = true;
                    s.progress = null;
                    // A display flush can resume decoding from the queue without receiving any bytes.
                    if (receiving) { receivedImage = true; }
                }
                return ok;
            };
            const origFlip = r._display.flip.bind(r._display);
            r._display.flip = (...args) => {
                const release = s.fbuRelease;
                const tap = !args[0] && s.fbuImage && s.shown && pendingTap?.stream === s && release ? pendingTap : null;
                if (!args[0]) { s.fbuImage = false; s.fbuRelease = null; }
                const result = origFlip(...args);
                if (tap) r._display.flush().then(() => paintedTap(tap, release));
                return result;
            };
            const origMessage = r._sock._eventHandlers.message;
            r._sock.on('message', () => {
                const receivedAt = performance.now();
                receivedImage = false;
                receiving = true;
                try { origMessage(); } finally { receiving = false; }
                if (stream !== s) { return; }
                const next = bufferedImageProgress(r);
                const advanced = next?.bytes > 0
                    && (!s.progress || s.progress.key !== next.key || next.bytes > s.progress.bytes);
                s.progress = next;
                if (receivedImage || advanced) { noteImageProgress(s, receivedAt); }
            });
            r.addEventListener('desktopname', (e) => onMarker(s, r, e.detail?.name));
            r.addEventListener('disconnect', () => { s.gone = true; streamEnded(s); });
            for (const type of ['securityfailure', 'credentialsrequired']) { r.addEventListener(type, () => streamEnded(s)); }
        }).catch(() => streamEnded(s));
    }

    // The desktop name phone:<stream_id>:<epoch> closes a full picture. Markers count in the order they arrive: another
    // stream's is ignored, and a later one replaces an earlier one, whatever their tokens.
    function onMarker(s, r, name) {
        // Only inside a framebuffer update that drew an image rectangle: a server name alone has drawn nothing.
        if (stream !== s || !(r._FBU?.rects > 0) || !s.fbuImage) return;
        const release = RELEASE_MARKER.exec(name || '');
        if (release) {
            const number = Number(release[3]);
            if (release[1] === s.id && Number(release[2]) === frame?.epoch && Number.isSafeInteger(number)) {
                s.fbuRelease = number;
            }
            return;
        }
        const m = MARKER.exec(name || '');
        if (!m || m[1] !== s.id) return;
        if (!checkAckDeadline(s)) { return; }
        const marker = { epoch: Number(m[2]), seq: ++s.arrived };
        if (s.ack) {
            clearAck(s, { abort: true });
            // A marker can arrive during decoding, before the socket handler credits that receipt's image bytes.
            queueMicrotask(() => { if (stream === s) { expectPicture(s); } });
        }
        const stale = () => stream !== s || s.arrived !== marker.seq;
        // The marker is read in the middle of its update: drawn means the update has ended and noVNC's queue has flushed.
        const drawn = () => {
            if (stale()) { return; }
            if (r._FBU && r._FBU.rects !== 0) { setTimeout(drawn, 16); return; }
            r._display.flush().then(() => { if (!stale()) { markerDrawn(s, r, marker); } });
        };
        r._display.flush().then(drawn);
    }

    function markerDrawn(s, r, marker) {
        if (r._fbWidth !== s.width || r._fbHeight !== s.height) { streamEnded(s); return; }   // not the picture it said
        if (!checkPictureDeadline(s)) { return; }
        s.marker = marker;
        if (!s.shown) {
            s.shown = true;
            streamWait = null;
            stage.dataset.stream = 'live';
            source = null; img.hidden = true; img.removeAttribute('src');
            if (message.textContent === STREAM_WAIT || message.textContent === STREAM_LOST) { setMessage(turnNote || notice); }
        }
        if (!streamReady()) { expectPicture(s); }
        if (stream === s) { acknowledge(s); }
        renderControls();
    }

    // The latest drawn marker is acknowledged once, when the frames report exactly its token; until then it is kept. A
    // stale_view answer means the controller has moved on (a replacement socket has a new epoch): that marker is
    // superseded, the RFB stays, fresh frame metadata is asked for, and the next matching marker is awaited, bounded by
    // the picture's original hard deadline. Any other refusal, or a stalled ACK beyond paintAckTimeoutMs, ends the stream.
    function acknowledge(s) {
        if (enrollmentUnconfirmed) { return; }
        const marker = s.marker;
        if (!marker || marker.seq !== s.arrived || s.ack || s.refusedMarker === marker.seq || s.acked === marker.seq) { return; }
        if (!frame?.stream || frame.stream_id !== s.id || frame.epoch !== marker.epoch || frameSight !== sight) { return; }
        const now = performance.now();
        if (!checkPictureDeadline(s, now)) { return; }
        const abort = new AbortController();
        const ack = { at: now + paintAckTimeoutMs, abort, timer: null };
        s.ack = ack;
        ack.timer = setTimeout(() => {
            if (s.ack === ack) { streamEnded(s); }
        }, paintAckTimeoutMs);
        schedulePictureDeadline(s);
        const finishAck = () => {
            if (enrollmentUnconfirmed || stream !== s || s.ack !== ack || !checkAckDeadline(s)) { return false; }
            clearAck(s);
            return true;
        };
        request({ action: 'paint', phone: selected, view, lifetime: s.generation, epoch: marker.epoch, ...appScope() }, abort.signal).then(() => {
            if (!finishAck()) { return; }
            s.acked = marker.seq;
            streamStreak += 1;
            streamLost = { generation: s.generation, route: s.route, count: 0 };
            pendingFoldFailure = null;
            if (plannedPreset?.candidate) { plannedPreset = null; }
            if (priorPlannedPreset?.candidate) { priorPlannedPreset = null; }
            if (streamReady()) {
                pictureArrived(s);
                if (frameSight === sight) { shown = frame; }
            }
            renderControls();
        }, (e) => {
            if (!finishAck()) { return; }
            if (e?.code !== 'stale_view') { streamEnded(s); return; }
            s.refusedMarker = marker.seq;
            expectPicture(s);
            if (stream === s) { schedule(s.generation, afterInputMs); }
        });
    }

    // The stream ended by itself (a disconnect, a refusal, a picture it cannot draw, no first paint, a refused paint):
    // the poll opens the next one after a wait that doubles with each failure of the same key, up to 8 waits. After
    // STREAM_TRIES streams in a row of one lifetime end before a paint was acknowledged, it asks for still pictures
    // (stream:false) until the next lifetime.
    // On Fold VNC, an unpainted end waits for positive authenticated controller-incarnation evidence (never a frameless
    // rotating reply): same-incarnation evidence attributes the failure, and a positively different incarnation or
    // retired selection discards it.
    function readIncarnation(reply) {
        if (!reply || (reply.status === 'rotating' && !reply.frame)) { return null; }
        if (reply.route && reply.route !== 'vnc') { return null; }
        return typeof reply.vnc_incarnation === 'string' && INCARNATION.test(reply.vnc_incarnation)
            ? reply.vnc_incarnation : null;
    }

    function sameFoldDebtScope(a, b) {
        return Boolean(a && b && a.generation === b.generation && a.route === 'vnc' && b.route === 'vnc'
            && a.phone === b.phone && a.scopeKey === b.scopeKey
            && a.incarnation !== null && a.incarnation === b.incarnation);
    }

    function recordFoldFailureDebt(s, { after = frameAsks, streak = streamStreak } = {}) {
        if (!s || s.acked || s.generation !== generation || s.route !== 'vnc' || s.incarnation === null
                || s.phone !== selected || s.scopeKey !== appScopeKey() || streak !== streamStreak) { return; }
        let priorCount = 0;
        let debtAfter = after;
        if (pendingFoldFailure) {
            if (pendingFoldFailure.streak !== streamStreak) {
                pendingFoldFailure = null;
            } else if (pendingFoldFailure.incarnation === null) {
                streamFailed(pendingFoldFailure.stream, pendingFoldFailure.streak);
            } else if (sameFoldDebtScope(pendingFoldFailure.stream, s)) {
                priorCount = Math.min(STREAM_TRIES, pendingFoldFailure.count);
                debtAfter = Math.max(pendingFoldFailure.after, after);
            }
        }
        pendingFoldFailure = { stream: s, after: debtAfter, incarnation: s.incarnation, count: priorCount + 1, streak };
    }

    function validStreamProof(reply, streamObj) {
        if (!reply || reply.route !== 'vnc' || !streamObj || streamObj.incarnation === null) { return null; }
        const replyInc = readIncarnation(reply);
        if (replyInc === null || replyInc !== streamObj.incarnation) { return null; }
        const f = reply.frame;
        if (!f || f.stream !== true || !STREAM_ID.test(f.stream_id || '') || f.stream_id === streamObj.id) { return null; }
        if (typeof reply.vnc_replaced_stream_id !== 'string' || !STREAM_ID.test(reply.vnc_replaced_stream_id)
                || reply.vnc_replaced_stream_id !== streamObj.id) { return null; }
        if (!Number.isSafeInteger(reply.vnc_applied_revision)) { return null; }
        return { streamId: streamObj.id, appliedRevision: reply.vnc_applied_revision, incarnation: replyInc };
    }

    function plannedMatchesStream(p, s) {
        return Boolean(p && s && !s.acked && s.route === 'vnc' && s.incarnation !== null
            && p.g === s.generation && p.g === generation
            && p.phone === s.phone && p.phone === selected
            && p.scopeKey === s.scopeKey && p.scopeKey === appScopeKey()
            && p.enrollment === s.enrollment && p.enrollment === enrollmentSeq
            && p.incarnation !== null && p.incarnation === s.incarnation);
    }

    function chargePlannedCandidate(p, { confirmed = false } = {}) {
        if (!p?.candidate) { return; }
        const { stream: s, after, streak } = p.candidate;
        p.candidate = null;
        p.proof = null;
        if (streak !== streamStreak || s.generation !== generation || s.phone !== selected || s.scopeKey !== appScopeKey()
                || s.incarnation === null || (controllerIncarnation !== null && controllerIncarnation !== s.incarnation)) {
            return;
        }
        if (confirmed) {
            streamFailed(s, streak);
        } else {
            recordFoldFailureDebt(s, { after, streak });
        }
    }

    function retireFailedPlannedPreset(p) {
        if (!p?.candidate) { return; }
        if (!p.proof && priorPlannedPreset?.settled && !priorPlannedPreset.candidate && !priorPlannedPreset.proof
                && p.candidate.streak === streamStreak
                && plannedMatchesStream(priorPlannedPreset, p.candidate.stream)
                && (controllerIncarnation === null || controllerIncarnation === p.candidate.incarnation)) {
            priorPlannedPreset.candidate = p.candidate;
            p.candidate = null;
            return;
        }
        chargePlannedCandidate(p, { confirmed: Boolean(p.proof) });
    }

    function streamEnded(s) {
        if (stream !== s) { return; }
        const failures = streamWait?.key === s.key ? streamWait.failures + 1 : 1;
        streamWait = { key: s.key, route: s.route, failures, at: performance.now() + waitMs * Math.min(8, 2 ** (failures - 1)) };
        const isFoldVnc = s.route === 'vnc' && s.incarnation !== null;
        if (!s.acked && isFoldVnc) {
            const holder = (plannedPreset && !plannedPreset.candidate && plannedMatchesStream(plannedPreset, s)) ? plannedPreset
                : (priorPlannedPreset && !priorPlannedPreset.candidate && plannedMatchesStream(priorPlannedPreset, s)) ? priorPlannedPreset
                : null;
            if (holder) {
                holder.candidate = { stream: s, after: frameAsks, incarnation: s.incarnation, streak: streamStreak };
            } else {
                recordFoldFailureDebt(s, { after: frameAsks, streak: streamStreak });
            }
        } else if (!s.acked) { streamFailed(s); }
        closeStream();
        if (!opened || s.generation !== generation) { return; }
        forget();
        if (frame?.stream) { setMessage(STREAM_LOST); }
        renderControls();
        schedule(generation, waitMs);
    }

    function resolvePlannedCandidate(p, reply, replyInc, askedAt, { allowPriorMatch = false } = {}) {
        if (!p || !p.candidate || p.proof) { return p; }
        const c = p.candidate;
        if (c.streak !== streamStreak || !plannedMatchesStream(p, c.stream)) {
            return null;
        }
        if (replyInc === null) {
            return (reply?.route && reply.route !== 'vnc') ? null : p;
        }
        if (replyInc !== c.incarnation) {
            return null;
        }
        const f = reply?.frame;
        const replacedOnSameIncarnation = Boolean(f?.stream === true && STREAM_ID.test(f.stream_id || '')
            && f.stream_id !== c.stream.id);
        if (askedAt <= c.after && !replacedOnSameIncarnation) { return p; }
        const proof = validStreamProof(reply, c.stream);
        if (proof) {
            if (allowPriorMatch && priorPlannedPreset?.settled && !priorPlannedPreset.candidate
                    && plannedMatchesStream(priorPlannedPreset, c.stream)
                    && proof.appliedRevision === priorPlannedPreset.version) {
                priorPlannedPreset = null;
                p.candidate = null;
                p.proof = null;
                return p;
            }
            if (p.settled) {
                if (proof.appliedRevision !== p.version) {
                    streamFailed(c.stream, c.streak);
                }
                return null;
            }
            p.proof = proof;
            return p;
        }
        streamFailed(c.stream, c.streak);
        return null;
    }

    function resolvePendingFoldFailure(reply, askedAt = Infinity) {
        if (reply && reply.status === 'rotating' && !reply.frame) { return; }
        const replyInc = readIncarnation(reply);
        if (replyInc !== null) {
            if (controllerIncarnation !== null && controllerIncarnation !== replyInc) {
                invalidateQualityLineage();
                streamStreak += 1;
                streamLost = { generation, route, count: 0 };
                streamWait = null;
                if (stillLifetime === generation) { stillLifetime = 0; stillRoute = null; }
                pendingFoldFailure = null;
                plannedPreset = null;
                priorPlannedPreset = null;
            }
            controllerIncarnation = replyInc;
            if (qualityPref?.phone === FOLD_PHONE && qualityPref.incarnation === null
                    && reply?.status !== 'refused' && reply?.vnc_quality === qualityPref.quality
                    && Number.isSafeInteger(reply?.vnc_quality_revision)
                    && reply.vnc_quality_revision === qualityPref.version) {
                qualityPref = { ...qualityPref, epoch: qualityLineageEpoch, incarnation: replyInc };
            }
        }
        const f = reply?.frame;
        const d = pendingFoldFailure;
        if (d) {
            if (d.streak !== streamStreak || d.stream.generation !== generation || d.stream.phone !== selected
                    || d.stream.scopeKey !== appScopeKey()) {
                pendingFoldFailure = null;
            } else if (d.incarnation !== null && replyInc === null) {
                if (reply?.route && reply.route !== 'vnc') { pendingFoldFailure = null; }
            } else if (d.incarnation !== null && replyInc !== d.incarnation) {
                pendingFoldFailure = null;
            } else {
                const replacedOnSameIncarnation = Boolean(d.incarnation !== null && replyInc === d.incarnation
                    && f?.stream === true && STREAM_ID.test(f.stream_id || '') && f.stream_id !== d.stream.id);
                if (askedAt > d.after || replacedOnSameIncarnation) {
                    pendingFoldFailure = null;
                    for (let i = 0; i < d.count; i += 1) { streamFailed(d.stream, d.streak); }
                }
            }
        }
        priorPlannedPreset = resolvePlannedCandidate(priorPlannedPreset, reply, replyInc, askedAt);
        plannedPreset = resolvePlannedCandidate(plannedPreset, reply, replyInc, askedAt, { allowPriorMatch: true });
    }

    // Only the current lifetime's and streak's streams count.
    function streamFailed(s, streak = streamStreak) {
        if (s.generation !== generation || streak !== streamStreak) { return; }
        const prior = streamLost.generation === s.generation ? streamLost.count : 0;
        streamLost = { generation: s.generation, route: s.route, count: prior + 1 };
        if (streamLost.count >= STREAM_TRIES) {
            stillLifetime = s.generation;
            stillRoute = s.route;
        }
    }

    // reopening: the next stream takes its place at once, so the screen stays and keeps focus.
    function closeStream({ reopening = false } = {}) {
        const s = stream;
        if (!s) { return; }
        if (pendingTap?.stream === s) pendingTap = null;
        stream = null;   // Any pending ACK now belongs to a detached stream.
        pictureArrived(s);
        clearAck(s, { abort: true });
        if (shown?.stream) { shown = null; }
        endGesture();
        cancelPresses();
        if (!reopening && opened && img.hidden && screen.contains(doc.activeElement)) { root.focus({ preventScroll: true }); }
        delete stage.dataset.stream;
        s.host.remove();
        // Not from inside noVNC's own handler (an event): it would go on with a disconnecting RFB.
        if (s.rfb) {
            setTimeout(() => {
                if (s.gone || ['disconnecting', 'disconnected'].includes(s.rfb._rfbConnectionState)) { return; }
                try { s.rfb.disconnect(); } catch (e) { /* already gone */ }
            }, 0);
        }
    }

    // Detach any held Sharpen so it cannot block re-registration or release pending control twice.
    function releaseSharp(req = activeSharp) {
        if (!req || req.pendingReleased) { return; }
        req.pendingReleased = true;
        if (activeSharp === req) { activeSharp = null; }
        if (req.g === generation) { pending = Math.max(0, pending - 1); }
    }

    // Current stale-view invalidation: revoke authority until a matching current refresh confirms enrollment.
    function invalidateEnrollment() {
        enrollmentSeq += 1;
        enrollmentUnconfirmed = true;
        refreshFrame = true;
        for (const p of [priorPlannedPreset, plannedPreset]) {
            if (p?.candidate) {
                recordFoldFailureDebt(p.candidate.stream, {
                    after: Math.max(p.candidate.after, frameAsks),
                    streak: p.candidate.streak,
                });
            }
        }
        priorPlannedPreset = null;
        plannedPreset = null;
        invalidateQualityLineage();
        if (pendingFoldFailure) {
            pendingFoldFailure.after = Math.max(pendingFoldFailure.after, frameAsks);
        }
        releaseSharp();
        forget();
        closeStream();
    }

    function clearFoldVncAuthority() {
        effectiveQuality = null;
        foldVncSeen = false;
        controllerIncarnation = null;
        pendingFoldFailure = null;
        plannedPreset = null;
        priorPlannedPreset = null;
        invalidateQualityLineage();
        releaseSharp();
    }

    function clearFoldVncBudget(nextRoute = null) {
        if (streamLost.generation === generation && streamLost.route === 'vnc') {
            streamStreak += 1;
            streamLost = { generation, route: nextRoute, count: 0 };
        }
        if (streamWait?.route === 'vnc') { streamWait = null; }
        if (stillLifetime === generation && stillRoute === 'vnc') {
            stillLifetime = 0;
            stillRoute = null;
        }
    }

    // Internal Fold VNC effective quality, used only to decide whether Sharpen is offered.
    function readEffectiveQuality(reply) {
        if (Object.hasOwn(QUALITIES, reply?.vnc_effective_quality ?? '')) { return reply.vnc_effective_quality; }
        return reply?.vnc_profile === 'saver' ? 'lq' : null;
    }

    function invalidateQualityLineage() {
        qualityLineageEpoch += 1;
        lastQualitySave = null;
        if (qualityPref?.incarnation) { qualityPref = { ...qualityPref, incarnation: null }; }
    }

    function captureQualityLineage() {
        return {
            g: generation, enrollment: enrollmentSeq, scope: appScopeKey(),
            epoch: qualityLineageEpoch, incarnation: controllerIncarnation,
        };
    }

    function currentQualityLineage(lineage) {
        return lineage.g === generation && lineage.enrollment === enrollmentSeq
            && lineage.scope === appScopeKey() && lineage.epoch === qualityLineageEpoch;
    }

    function clearQualityRead() {
        qualityReadToken += 1;
        qualityReadAbort?.abort();
        qualityReadAbort = null;
        clearTimeout(qualityRetryTimer);
        qualityRetryTimer = null;
    }

    async function loadQuality(phone = selected) {
        if (!opened || phone !== FOLD_PHONE || selected !== phone) { return; }
        clearQualityRead();
        const token = qualityReadToken;
        const lineage = captureQualityLineage();
        const { g } = lineage;
        const abort = qualityReadAbort = new AbortController();
        let reply;
        let failed = false;
        try {
            reply = await request({ action: 'quality', phone }, abort.signal);
        } catch (e) { failed = true; }
        if (qualityReadAbort === abort) { qualityReadAbort = null; }
        if (token !== qualityReadToken || g !== generation || !opened || selected !== phone) { return; }
        if (!currentQualityLineage(lineage) || qualityReadbackPending) {
            qualityReadbackPending = true;
            if (!qualitySaving) {
                qualityReadbackPending = false;
                qualityReloading = true;
                renderControls();
                loadQuality(phone);
            }
            return;
        }
        if (failed) {
            qualityRetryTimer = setTimeout(() => {
                qualityRetryTimer = null;
                if (token === qualityReadToken && g === generation && opened && selected === phone && !qualitySaving) {
                    loadQuality(phone);
                }
            }, waitMs);
            return;
        }
        if (!Object.hasOwn(QUALITIES, reply?.quality ?? '') || !Number.isSafeInteger(reply?.version)) {
            qualityReloading = false;
            renderControls();
            return;
        }
        qualityReloading = false;
        qualityPref = { phone, quality: reply.quality, version: reply.version, epoch: lineage.epoch,
            incarnation: lineage.incarnation };
        renderControls();
    }

    async function saveQuality(value) {
        const phone = selected;
        if (!opened || phone !== FOLD_PHONE || choosingApp || qualitySaving || qualityReloading || qualityReadbackPending
            || !qualityPref || qualityPref.phone !== phone || !Object.hasOwn(QUALITIES, value)) { return; }
        clearQualityRead();
        const expectedVersion = qualityPref.version;
        const lineage = captureQualityLineage();
        const frameAsk = inflight === generation ? frameAsks : null;
        const save = { lineage, phone };
        qualitySaving = save;
        if (plannedPreset) {
            const prev = plannedPreset;
            plannedPreset = null;
            const keepPrior = Boolean(
                prev.settled && !prev.proof && Number.isSafeInteger(prev.version)
                && (prev.candidate
                    ? prev.candidate.streak === streamStreak && plannedMatchesStream(prev, prev.candidate.stream)
                    : Boolean(stream && plannedMatchesStream(prev, stream)))
            );
            if (keepPrior) {
                if (priorPlannedPreset?.candidate) {
                    chargePlannedCandidate(priorPlannedPreset, { confirmed: Boolean(priorPlannedPreset.proof) });
                }
                priorPlannedPreset = prev;
            } else if (prev.candidate) {
                chargePlannedCandidate(prev, { confirmed: Boolean(prev.proof) });
            }
        }
        plannedPreset = (route === 'vnc' && controllerIncarnation !== null) ? {
            save, g: generation, phone, scopeKey: appScopeKey(), enrollment: enrollmentSeq,
            incarnation: controllerIncarnation, settled: false, version: null, candidate: null, proof: null,
        } : null;
        renderControls();
        let reply = null, failed = null;
        try {
            reply = await request({ action: 'set_quality', phone, quality: value, expected_version: expectedVersion });
        } catch (e) {
            failed = e;
        }
        if (qualitySaving === save) { qualitySaving = null; }
        if (!opened) {
            if (plannedPreset?.save === save) { plannedPreset = null; }
            return;
        }
        if (!currentQualityLineage(save.lineage) || selected !== save.phone) {
            if (plannedPreset?.save === save) { plannedPreset = null; }
            if (selected === FOLD_PHONE) {
                qualityReadbackPending = false;
                qualityReloading = true;
                renderControls();
                loadQuality(FOLD_PHONE);
                return;
            }
            renderControls();
            return;
        }
        if (failed) {
            if (plannedPreset?.save === save) {
                const p = plannedPreset;
                plannedPreset = null;
                retireFailedPlannedPreset(p);
            }
            if (failed.status === 409) {
                if (failed.code && failed.code !== 'stale_quality' && !waitingToRetry()) {
                    setMessage(errorText(failed), false);
                }
                qualityReadbackPending = false;
                qualityReloading = true;
                renderControls();
                loadQuality(phone);
                if (stillLifetime === generation && !waitingToRetry()) { schedule(generation, afterInputMs); }
                return;
            }
            if (!waitingToRetry()) { setMessage(errorText(failed), false); }
            if (qualityReadbackPending) {
                qualityReadbackPending = false;
                qualityReloading = true;
                renderControls();
                loadQuality(phone);
            } else {
                renderControls();
            }
            if (stillLifetime === generation && !waitingToRetry()) { schedule(generation, afterInputMs); }
            return;
        }
        if (Object.hasOwn(QUALITIES, reply?.quality ?? '') && Number.isSafeInteger(reply?.version)) {
            if (plannedPreset?.save === save) {
                const p = plannedPreset;
                p.settled = true;
                p.version = reply.version;
                if (p.proof) {
                    plannedPreset = null;
                    if (p.candidate && (!plannedMatchesStream(p, p.candidate.stream)
                            || p.proof.appliedRevision !== p.version
                            || p.proof.streamId !== p.candidate.stream.id
                            || p.proof.incarnation !== p.candidate.incarnation)) {
                        chargePlannedCandidate(p, { confirmed: true });
                    }
                }
            }
            if (qualityReadbackPending) {
                qualityReadbackPending = false;
                qualityReloading = true;
                renderControls();
                loadQuality(phone);
            } else {
                qualityPref = { phone, quality: reply.quality, version: reply.version, epoch: lineage.epoch,
                    incarnation: lineage.incarnation };
                lastQualitySave = { lineage, frameAsk, fromVersion: expectedVersion, toVersion: reply.version };
                renderControls();
            }
        } else {
            if (plannedPreset?.save === save) {
                const p = plannedPreset;
                plannedPreset = null;
                retireFailedPlannedPreset(p);
            }
            qualityReadbackPending = false;
            qualityReloading = true;
            renderControls();
            loadQuality(phone);
        }
        if ((route === 'vnc' || stillLifetime === generation) && !waitingToRetry()) { schedule(generation, afterInputMs); }
    }

    function holdsControl() { return Boolean(opened && selected && mode === 'owner' && pending === 0); }
    function canInput() {
        return Boolean(holdsControl() && !watchOnly && !enrollmentUnconfirmed && !activeSharp && !rotation
            && presence?.ready() && presence.focused()
            && status === 'ready' && vncProfile !== 'sharp' && frame && shown && shown.key === frame.key
            && (!frame.stream || streamReady()));
    }

    // ---------- placement ----------
    function place() {
        const compact = cover.matches;
        moreKeys.hidden = !compact;
        keyMenu.hidePopover();
        (compact ? keyMenu : keyRow).append(...extraKeys);
        (compact ? menu : appSection).append(appPicker);
    }

    // ---------- the controller ----------
    const waitingToRetry = () => status === 'timeout' || status === 'refused';

    function schedule(g, ms) {
        if (g !== generation || !opened || activeSharp || waitingToRetry()) { return; }
        clearTimeout(timer);
        timer = setTimeout(() => tick(g), ms);
    }

    function isOlderQualityVersion(older, newer) {
        if (!Number.isSafeInteger(older) || !Number.isSafeInteger(newer) || older >= newer) { return false; }
        // Migrated legacy versions are negative and advance -1 -> 1; default 0 never supersedes a migrated version.
        return !(older < 0 && newer === 0);
    }

    function isSupersededQualityRefusal(reply, askedAt, askedIncarnation) {
        if (reply?.status !== 'refused' || selected !== FOLD_PHONE || reply?.route !== 'vnc') { return false; }
        const currentVersion = qualityPref?.phone === FOLD_PHONE ? qualityPref.version : null;
        if (currentVersion === null || !Number.isSafeInteger(reply?.vnc_quality_revision)) { return false; }
        if (!isOlderQualityVersion(reply.vnc_quality_revision, currentVersion)) { return false; }
        const replyInc = readIncarnation(reply);
        if (replyInc === null) { return false; }
        if (controllerIncarnation !== null) {
            return askedIncarnation === replyInc && replyInc === controllerIncarnation && qualityPref.incarnation === replyInc;
        }
        return Boolean(
            askedIncarnation === null
            && lastQualitySave
            && lastQualitySave.frameAsk === askedAt
            && currentQualityLineage(lastQualitySave.lineage)
            && lastQualitySave.toVersion === currentVersion
            && (reply.vnc_quality_revision === lastQualitySave.fromVersion
                || isOlderQualityVersion(reply.vnc_quality_revision, lastQualitySave.fromVersion))
        );
    }

    async function tick(g) {
        timer = null;
        if (g !== generation || !opened || !selected || choosingApp || activeSharp || waitingToRetry()) { return; }
        if (inflight === g) { schedule(g, afterInputMs); return; }
        inflight = g;
        const asked = revision, askedAt = ++frameAsks;
        const sentRefresh = refreshFrame, askedEnrollment = enrollmentSeq;
        const askedIncarnation = controllerIncarnation;
        const selectRouteOnFrame = selectTransport;
        selectTransport = false;
        const abort = frameAbort = new AbortController();
        let reply;
        try {
            reply = await request({ action: 'frame', phone: selected, view, lifetime: g, stream: stillLifetime !== g,
                ...(sentRefresh ? { refresh: true } : {}), ...(selectRouteOnFrame ? { select_route: true } : {}),
                ...appScope() }, abort.signal);
        } catch (e) {
            if (inflight === g) { inflight = null; }
            if (g !== generation || !opened) { return; }
            // A restarted controller no longer knows this view: the next frame registers the same view and lifetime
            // again. (A dropped stream alone keeps the selection: it never reaches here.)
            const currentEnrollment = askedEnrollment === enrollmentSeq;
            const sharpAdvanced = Boolean(activeSharp && asked === activeSharp.beforeRevision);
            const staleEnrollment = currentEnrollment && (asked === revision || sharpAdvanced) && e?.code === 'stale_view';
            if (staleEnrollment) { invalidateEnrollment(); }
            // Refused for a revision a control change has since left behind: it never shows.
            if ((asked === revision || staleEnrollment) && currentEnrollment) {
                const timedOut = e?.code === 'phone_frame_timeout';
                const conflict = e?.status === 409;
                if (conflict || e?.status === 400) {
                    const paused = timedOut ? 'timeout' : 'refused';
                    status = paused;
                    link.frame(null, true);
                    route = null;
                    renderFrame(null);
                    renderControls();
                    setMessage(errorText(e), true);
                    const canRetry = conflict && (staleEnrollment ? !retriedStaleView : !retriedRefusal);
                    if (canRetry) {
                        if (staleEnrollment) { retriedStaleView = true; } else { retriedRefusal = true; }
                        timer = setTimeout(() => {
                            if (g !== generation || !opened || status !== paused) { return; }
                            if (e.code === 'stale_route' && appRoute) { selectRoute(appRoute.package); return; }
                            status = 'offline';
                            tick(g);
                        }, refusedRetryMs);
                    }
                    return;
                }
                status = 'offline';
                link.frame(null, true);
                route = null;
                forget();
                renderControls();
                setMessage(errorText(e));
                schedule(g, waitMs);
            } else { schedule(g, afterInputMs); }
            return;
        } finally {
            if (frameAbort === abort) { frameAbort = null; }
        }
        if (inflight === g) { inflight = null; }
        if (g !== generation || !opened) { return; }
        // While enrollment is unconfirmed, only a matching current refresh establishes authority.
        if (enrollmentUnconfirmed && (!sentRefresh || askedEnrollment !== enrollmentSeq)) {
            schedule(g, afterInputMs);
            return;
        }
        // A control change started or settled since this frame was asked for: it is older than them.
        if (asked !== revision) { schedule(g, afterInputMs); return; }
        if (enrollmentUnconfirmed) {
            enrollmentUnconfirmed = false;
            retriedStaleView = false;
        }
        retriedRefusal = false;
        if (isSupersededQualityRefusal(reply, askedAt, askedIncarnation)) {
            schedule(g, afterInputMs);
            return;
        }
        status = reply?.status || 'offline';
        agentLabel = typeof reply?.agent_label === 'string' && reply.agent_label.length <= 80 ? reply.agent_label : '';
        link.frame(reply?.frame?.stream === true ? reply.phone_link : null, status === 'offline');
        notice = reply?.vnc_notice || '';
        vncProfile = reply?.vnc_profile || null;
        // A control change made elsewhere (the agents, another viewer, Telegram) forgets the picture input aimed at.
        const v = reply?.control_version;
        if (Number.isInteger(v) && v !== version) {
            rotation = null; turnNote = ''; forget();
            if (pending === 0) { version = v; }
        }
        if (reply?.mode && pending === 0) { mode = reply.mode; }
        const nextRoute = reply?.route ?? null;
        if (route !== nextRoute) {
            const wasVnc = route === 'vnc';
            route = nextRoute;
            if (nextRoute && nextRoute !== 'vnc') {
                if (wasVnc || foldVncSeen || effectiveQuality !== null || controllerIncarnation !== null || pendingFoldFailure !== null) {
                    clearFoldVncAuthority();
                }
                clearFoldVncBudget(nextRoute);
            }
            forget();
        }
        if (reply?.route) {
            if (reply.route !== 'vnc') { effectiveQuality = null; }
            else {
                if (selected === FOLD_PHONE) { foldVncSeen = true; }
                effectiveQuality = readEffectiveQuality(reply);
            }
        }
        resolvePendingFoldFailure(reply, askedAt);
        if (status === 'rotating' || (rotation && !(rotation.settled && status === 'ready'))) {
            // Keep the last picture visible until the controller verifies the turn.
            forget();
        } else {
            if (rotation) { rotation = null; forget(); }
            if (reply?.rotation === 'unchanged') { turnNote = KEPT_ORIENTATION; }
            renderFrame(reply?.frame, reply, askedAt);
        }
        if (priorPlannedPreset?.settled && !priorPlannedPreset.candidate
                && priorPlannedPreset.incarnation === readIncarnation(reply)
                && reply?.vnc_applied_revision === priorPlannedPreset.version) {
            priorPlannedPreset = null;
        }
        if (plannedPreset?.settled && !plannedPreset.candidate && plannedPreset.incarnation === readIncarnation(reply)
                && reply?.vnc_applied_revision === plannedPreset.version) {
            plannedPreset = null;
        }
        if (frame && status === 'ready') { refreshFrame = false; }
        if (rotation || status === 'rotating') { setMessage('Rotating…'); }
        else if (status === 'starting') { setMessage('Starting ' + selected + '…'); }
        else if (status === 'busy') { setMessage(selected + ' is in use via ' + reply.active_route.toUpperCase() + '.'); }
        // A known failed start: paused like a refusal, with Try again.
        else if (waitingToRetry()) { setMessage(notice || errorText({ status: 409, code: 'phone_display' }), true); }
        else if (status === 'offline') { setMessage(notice || selected + ' is offline. It is tried again in a moment.'); }
        else if (!frame) { setMessage(notice || 'Waiting for the first picture…'); }
        else if (frame.stream && !stream?.shown) { setMessage(stream ? STREAM_WAIT : STREAM_LOST); }
        else { setMessage(turnNote || reply?.vnc_notice || ''); }
        const needsRefusalReadback = Boolean(
            status === 'refused' && selected === FOLD_PHONE && reply?.route === 'vnc'
            && Number.isSafeInteger(reply?.vnc_quality_revision)
            && (Boolean(qualitySaving || qualityReadAbort || qualityReloading)
                || qualityPref?.phone !== FOLD_PHONE
                || qualityPref.version !== reply.vnc_quality_revision
                || qualityPref.epoch !== qualityLineageEpoch
                || (Object.hasOwn(QUALITIES, reply.vnc_quality ?? '') && qualityPref.quality !== reply.vnc_quality))
        );
        if (needsRefusalReadback) {
            if (qualitySaving || qualityReadAbort || qualityReloading) {
                qualityReadbackPending = true;
            } else {
                qualityReadbackPending = false;
                qualityReloading = true;
            }
        }
        renderControls();
        if (needsRefusalReadback && !qualityReadbackPending) { loadQuality(FOLD_PHONE); }
        const nextMs = frame?.stream && stillLifetime === g ? afterInputMs
            : status === 'ready' ? pollMs
            : status === 'rotating' && route === 'adb' ? afterInputMs : waitMs;
        schedule(g, nextMs);
    }

    async function listPhones() {
        const g = generation;
        setMessage('Looking for phones…');
        let reply;
        try {
            reply = await request({ action: 'list' });
        } catch (e) {
            if (g === generation && opened) { setMessage(errorText(e), true); }
            return;
        }
        if (g !== generation || !opened) { return; }
        phones = Array.isArray(reply?.phones) ? reply.phones.filter(p => p && typeof p.name === 'string'
            && p.name.length > 0 && p.name.length <= 80).map(p => ({
            name: p.name, platform: typeof p.platform === 'string' ? p.platform.slice(0, 80) : '',
        })) : [];
        if (requestedDevice !== undefined || !phones.some((p) => p.name === selected)) {
            chooseDraft(listedPhone(requestedDevice));
        }
        connectSelected();
    }

    function listedPhone(device) {
        if (device) { return phones.find((p) => p.name === device)?.name || null; }
        return (phones.find((p) => p.name === 'dev phone') || phones[0])?.name || null;
    }

    function connectSelected() {
        renderPicker();
        if (!selected) {
            detachPresence();
            setMessage(requestedDevice && phones.length ? errorText({ code: 'phone_unavailable' }) : '', Boolean(requestedDevice));
            renderControls();
            return;
        }
        setMessage('Connecting to ' + selected + '…');
        renderControls();
        if (selected === FOLD_PHONE && !qualitySaving) { loadQuality(FOLD_PHONE); }
        attachPresence();
        return tick(generation);
    }

    function restart() {
        watchOnly = false;
        link.frame(null);
        reconnectGeneration = null;
        clearControlHint();
        releaseSharp();
        clearQualityRead();
        qualityPref = null;
        qualityReloading = false;
        qualityReadbackPending = false;
        lastQualitySave = null;
        generation += 1;
        revision += 1;
        enrollmentSeq += 1;
        enrollmentUnconfirmed = false;
        retriedStaleView = false;
        controllerIncarnation = null;
        qualityLineageEpoch = 0;
        foldVncSeen = false;
        pendingFoldFailure = null;
        plannedPreset = null;
        priorPlannedPreset = null;
        streamStreak += 1;
        stillRoute = null;
        frameAbort?.abort(); frameAbort = null;
        clearTimeout(timer); timer = null; inflight = null; refreshFrame = true; selectTransport = false;
        mode = null; version = null; status = null; vncProfile = null; pending = 0; stopping = 0;
        agentLabel = '';
        effectiveQuality = null;
        route = null; rotation = null; turnNote = ''; choosingApp = false;
        renderFrame(null);
    }

    async function reconnectScreen() {
        if (!canReconnect()) { return; }
        retriedRefusal = false;
        restart();
        const g = reconnectGeneration = generation;
        try {
            await connectSelected();
        } finally {
            if (reconnectGeneration === g) {
                reconnectGeneration = null;
                renderControls();
            }
        }
    }

    function chooseDraft(phone) {
        if (selected) { drafts.set(selected, { text: keyField.value, note: keyNote.textContent }); }
        selected = phone;
        const kept = drafts.get(phone);
        drafts.delete(phone);
        keyField.value = kept?.text || '';
        setNote(kept?.note || '');
    }

    function retireView(keepalive = false) {
        if (selected) { request({ action: 'close', view, lifetime: generation }, undefined, keepalive).catch(() => {}); }
    }

    function choose(name) {
        if (!opened || (name === selected && !appRoute && !choosingApp && !waitingToRetry())) { return; }
        retriedRefusal = false;
        restart();
        chooseDraft(name);
        appRoute = null;
        packageInput.value = '';
        renderAppRoute();
        connectSelected();
    }

    async function selectRoute(packageName, { target, deliberate = false } = {}) {
        if (deliberate) { retriedRefusal = false; }
        const retainedFoldQuality = selected === FOLD_PHONE && qualityPref?.phone === FOLD_PHONE ? qualityPref : null;
        restart();
        // Retire input while the route is being resolved. Its next frame needs a newer lifetime.
        retireView();
        const g = ++generation;
        choosingApp = true;
        renderAppRoute();
        renderControls();
        let route;
        try {
            route = await request(target ? { action: 'set_route', ...appScope(), ...target }
                                         : { action: 'route', package: packageName });
        } catch (e) {
            if (g !== generation || !opened) { return; }
            if (retainedFoldQuality && selected === FOLD_PHONE && !qualityPref) {
                qualityPref = { ...retainedFoldQuality, epoch: null, incarnation: null };
            }
            if (target && e?.code === 'stale_route') { selectRoute(packageName); return; }
            choosingApp = false;
            renderAppRoute();
            renderControls();
            setMessage(errorText(e));
            if (selected === FOLD_PHONE && !qualitySaving) { loadQuality(FOLD_PHONE); }
            if (selected) { attachPresence(); schedule(g, waitMs); }
            return;
        }
        if (g !== generation || !opened) { return; }
        acceptRoute(route, deliberate);
    }

    function acceptRoute(route, deliberate) {
        // A Stop sent while looking up the route belongs to the old selection.
        restart();
        appRoute = route;
        selectTransport = deliberate;
        packageInput.value = route.package;
        const previousDevice = selected;
        const device = route.available ? route.phone : null;
        // Refreshing a stale app route corrects the entry for the original selection.
        if (device && (deliberate || device !== previousDevice)) {
            // Back restores the entry on which the lookup started. Keep its Forward entry.
            if (!rememberDevice(device, !deliberate)) return;
        }
        chooseDraft(device);
        renderPicker();
        renderAppRoute();
        renderControls();
        setMessage(selected ? 'Connecting to ' + selected + '…' : routeKey(route) + ' is unavailable.');
        if (selected === FOLD_PHONE && !qualitySaving) { loadQuality(FOLD_PHONE); }
        attachPresence();
        if (selected) { tick(generation); }
    }

    // takeover, resume and stop: scoped to the selected phone. Give back (resume) carries the control version it was
    // decided at; Stop and Take control never wait for one. Only the latest change's reply or refusal shows, and input
    // ends while any change is on its way and until a picture accepted after it has decoded.
    async function control(action) {
        const g = generation, phone = selected;
        if (!phone || !opened) { return; }
        const isLaunch = action === 'launch';
        if (isLaunch && (!canInput() || route !== 'adb' || appRoute?.route !== 'adb')) { return; }
        const id = ++lastControl;
        const isStop = action === 'stop';
        const body = { action, phone, ...(action === 'stop' ? {} : appScope()),
            ...(action === 'resume' ? { control_version: version } : {}),
            ...(isLaunch ? { view, lifetime: g, epoch: frame.epoch } : {}) };
        releaseSharp();
        revision += 1; pending += 1; if (isStop) { stopping += 1; closeStream(); }
        rotation = null; turnNote = '';
        forget();
        renderControls();
        try {
            const sent = request(body);
            if (isLaunch) { focusViewport(); }
            const reply = await sent;
            if (g === generation && id === lastControl && (version === null || reply.control_version >= version)) {
                if (reply?.mode) { mode = reply.mode; }
                if (Number.isInteger(reply?.control_version)) { version = reply.control_version; }
            }
        } catch (e) {
            if (g === generation && id === lastControl) { setMessage(errorText(e), waitingToRetry()); }
        } finally {
            if (g === generation) {
                revision += 1; pending -= 1; if (isStop) { stopping -= 1; }
                forget();
                renderControls(); schedule(g, afterInputMs);
            }
        }
    }

    // Sharpen: one sharp still at the current picture, guarded by its epoch and captured enrollment/source ownership.
    async function changeProfile(profile) {
        if (profile !== 'sharp' || route !== 'vnc' || !['lq', 'mq'].includes(effectiveQuality) || !canInput()) { return; }
        const req = {
            g: generation, id: ++lastControl, enrollment: enrollmentSeq, phone: selected, route,
            scopeKey: appScopeKey(), frameKey: frame.key, streamId: stream?.id ?? null,
            version, mode, beforeRevision: revision, pendingReleased: false,
        };
        const body = { action: 'profile', phone: selected, profile, view, lifetime: req.g, epoch: frame.epoch, ...appScope() };
        activeSharp = req;
        clearTimeout(timer); timer = null;
        revision += 1; pending += 1; forget();
        renderControls();
        let reply = null, failed = null;
        try {
            reply = await request(body);
        } catch (e) {
            failed = e;
        }
        const wasActive = activeSharp === req;
        const stillOwned = wasActive && req.g === generation && opened && !enrollmentUnconfirmed
            && req.enrollment === enrollmentSeq && req.id === lastControl && req.phone === selected
            && req.route === route && req.scopeKey === appScopeKey()
            && req.version === version && req.mode === mode;
        if (!stillOwned) {
            releaseSharp(req);
            if (wasActive && req.g === generation && opened) {
                renderControls();
                schedule(req.g, afterInputMs);
            }
            return;
        }
        releaseSharp(req);
        revision += 1; forget();
        if (failed) {
            if (failed.code === 'stale_view') { invalidateEnrollment(); }
            setMessage(errorText(failed));
            renderControls();
            schedule(req.g, afterInputMs);
            return;
        }
        const sharp = reply?.frame || null;
        if (sharp) {
            status = 'ready'; vncProfile = 'sharp';
            renderFrame(sharp);
        }
        renderControls();
        schedule(req.g, sharp ? pollMs : afterInputMs);
    }

    // ---------- input: one at a time, in order, for the open phone only ----------
    function dropQueue() {
        const q = queue;
        queue = null;
        if (q) { q.dead = true; q.items.splice(0); }
        if (sending) { finishDraft(sending.dispatched ? NOTES.unknown : NOTES.unsent); }
    }

    function enqueue(action, extra = {}) {
        if (!canInput() || ((action === 'rotate' || action === 'type_draft') && route !== 'adb')) { return false; }
        presence.report('activity');
        if (!queue || queue.generation !== generation) {
            dropQueue();
            queue = { generation, phone: selected, items: [], running: false, dead: false };
        }
        const draft = action === 'type_draft' ? { dispatched: false } : null;
        if (draft) { sending = draft; keyField.readOnly = true; setNote(''); }
        turnNote = '';
        queue.items.push({ action, extra, epoch: frame.epoch, key: frame.key, draft });
        pump(queue);
        return true;
    }

    async function pump(q) {
        if (q.running) { return; }
        q.running = true;
        while (!q.dead && q.items.length) {
            const item = q.items[0];
            if (q.generation !== generation || !canInput() || frame.key !== item.key) { dropQueue(); break; }
            q.items.shift();
            if (item.action === 'rotate') { await turn(q, item.epoch); break; }
            if (item.draft) { item.draft.dispatched = true; }
            try {
                const reply = await request({ action: item.action, phone: q.phone, view, lifetime: q.generation,
                    epoch: item.epoch, ...item.extra, ...appScope() });
                if (item.draft && item.draft === sending) {
                    if (reply?.done !== true) { throw new Error('bad_answer'); }
                    finishDraft('');
                    if (keysBar.contains(doc.activeElement)) { focusViewport(); }
                }
            } catch (e) {
                // A queue a control change already dropped leaves its draft and note alone.
                const current = q === queue;
                if (item.draft && item.draft === sending) {
                    const code = e?.code;
                    finishDraft(code === 'phone_text_percent_s' ? NOTES.percent
                        : PRE_WRITE_REFUSALS.has(code) ? NOTES.unsent : NOTES.unknown);
                }
                if (current) { dropQueue(); }
                q.dead = true;
                if (current && q.generation === generation) {
                    if (!item.draft) { setMessage(errorText(e)); }
                    schedule(generation, afterInputMs);
                }
                break;
            }
            if (q.generation === generation) { schedule(generation, afterInputMs); }
        }
        q.running = false;
    }

    async function turn(q, epoch) {
        const r = rotation = { settled: false };
        revision += 1;
        forget();
        setMessage('Rotating…');
        renderControls();
        let failed;
        try {
            await request({ action: 'rotate', phone: q.phone, view, lifetime: q.generation, epoch, ...appScope() });
        } catch (e) { failed = e; }
        if (rotation !== r || q.generation !== generation) { return; }
        revision += 1;
        if (failed) { rotation = null; setMessage(errorText(failed)); }
        else { r.settled = true; }
        renderControls();
        schedule(generation, afterInputMs);
    }

    // ---------- the screen: tap and swipe ----------
    function beginTap(started) {
        if (selected !== FOLD_PHONE || stream?.route !== 'vnc') return null;
        link.tap(null);
        if (document.hidden || performance.now() - started >= TAP_LIMIT_MS) return null;
        // A marked picture can be presented before the HTTP reply identifies the release it must follow.
        pendingTap = { started, stream, release: null, pictures: [] };
        return pendingTap;
    }

    function settleTap(tap, reply) {
        if (!tap || tap !== pendingTap) return;
        if (reply?.done !== true || !Number.isSafeInteger(reply.release) || reply.release <= 0) {
            pendingTap = null;
            return;
        }
        tap.release = reply.release;
        finishTap(tap);
    }

    function paintedTap(tap, release) {
        if (tap !== pendingTap || document.hidden || (tap.release !== null && release < tap.release)) return;
        // The pixel data has arrived and decoded. Let the browser present it before recording the delay.
        requestAnimationFrame(() => requestAnimationFrame(() => {
            if (tap !== pendingTap || document.hidden || !pictureShown()) return;
            const delay = performance.now() - tap.started;
            if (delay > TAP_LIMIT_MS) { pendingTap = null; return; }
            tap.pictures.push({ release, delay });
            finishTap(tap);
        }));
    }

    function finishTap(tap) {
        if (tap.release === null || pendingTap !== tap) return;
        const first = tap.pictures.find(picture => picture.release >= tap.release);
        if (!first) return;
        pendingTap = null;
        link.tap(first.delay);
    }

    // The live picture's canvas is the picture itself (noVNC centres it at the fitted size); the still one is fitted
    // inside the img's box. mapPoint handles both, letterbox included.
    function frameBox() {
        const canvas = frame?.stream && stream?.shown ? stream.host.querySelector('canvas') : null;
        return (canvas || img).getBoundingClientRect();
    }
    // A point of a press already begun: clamped to the picture's edge rather than dropped outside it.
    function pressPoint(e) {
        const box = frameBox();
        const scale = Math.min(box.width / frame.width, box.height / frame.height);
        if (!(scale > 0)) { return null; }
        const left = box.left + (box.width - frame.width * scale) / 2, top = box.top + (box.height - frame.height * scale) / 2;
        const clamp = (v, max) => Math.max(0, Math.min(max - 1, Math.floor(v)));
        return { x: clamp((e.clientX - left) / scale, frame.width), y: clamp((e.clientY - top) / scale, frame.height) };
    }
    function continuous() { return Boolean(streamReady() && route === 'vnc'); }

    function ripple(clientX, clientY) {
        const box = screen.getBoundingClientRect();
        const dot = node('span', { class: 'phone-ripple', 'aria-hidden': 'true' });
        dot.style.left = (clientX - box.left) + 'px';
        dot.style.top = (clientY - box.top) + 'px';
        screen.append(dot);
        void dot.offsetWidth;   // drawn once at its start, so the change below transitions
        dot.dataset.on = 'true';
        setTimeout(() => dot.remove(), 700);
    }

    // A press carries its own press_id and the epoch it began at to the end, a cancel included; it begins after the
    // previous press has settled.
    function startPress(gestureAtDown) {
        const { at } = gestureAtDown;
        presence.report('activity');
        turnNote = '';
        const phone = selected, g = generation, enrolled = enrollmentSeq, scope = appScope(), epoch = frame.epoch,
            id = pressId(), on = stream;
        // Each request is bounded: an answer that does not come in pointerTimeoutMs counts as lost.
        const send = (state, x, y) => {
            const abort = new AbortController();
            let timer;
            const late = new Promise((resolve, reject) => {
                timer = setTimeout(() => { abort.abort(); const e = new Error('timeout'); e.code = 'timeout'; reject(e); }, pointerTimeoutMs);
            });
            const tap = state === 'up' && gestureAtDown.tap && gestureAtDown.tapSeq === tapSeq
                ? beginTap(gestureAtDown.started) : null;
            const sent = Promise.resolve().then(() => request({ action: 'pointer', phone, view, lifetime: g, epoch,
                press_id: id, state, x, y, ...scope }, abort.signal));
            return Promise.race([sent, late]).then(reply => {
                settleTap(tap, reply);
                return reply;
            }, error => {
                settleTap(tap, null);
                throw error;
            }).finally(() => clearTimeout(timer));
        };
        const press = pointerGesture(send, at.x, at.y, { after: lastPress, onFail: (e) => {
            if (gesture?.press === press) { gesture = null; }
            if (g !== generation || !opened || enrolled !== enrollmentSeq || enrollmentUnconfirmed
                    || (on && stream !== on) || waitingToRetry()) { return; }
            setMessage(errorText(e));
            schedule(g, afterInputMs);
        }, onUnconfirmed: () => {
            // Neither the press's end nor its cancel is known to have arrived: close that very stream, so the controller
            // releases what it may still hold, and let the poll open the next. A newer stream is never touched.
            if (g === generation && opened && enrolled === enrollmentSeq && !enrollmentUnconfirmed && on && stream === on) {
                streamEnded(on);
            }
        } });
        presses.add(press);
        lastPress = press.settled;
        press.settled.then(() => {
            presses.delete(press);
            if (lastPress === press.settled) { lastPress = null; }
        });
        return press;
    }

    function onPointerDown(e) {
        if (!canInput() || e.button > 0 || gesture) { return; }
        const at = mapPoint(e.clientX, e.clientY, frameBox(), frame.width, frame.height);
        if (!at) { return; }
        e.preventDefault();
        screen.focus({ preventScroll: true });
        tapSeq += 1;
        gesture = { id: e.pointerId, x: e.clientX, y: e.clientY, at, key: frame.key, generation,
            started: performance.now(), dragged: false, tapSeq };
        pendingTap = null;
        try { screen.setPointerCapture(e.pointerId); } catch (err) { /* a synthetic pointer */ }
        if (continuous()) {
            gesture.press = startPress(gesture);
            ripple(e.clientX, e.clientY);
        }
    }
    function onPointerMove(e) {
        const g = gesture;
        if (!g || g.id !== e.pointerId) { return; }
        if (Math.hypot(e.clientX - g.x, e.clientY - g.y) > TAP_SLOP) g.dragged = true;
        if (!g.press) return;
        e.preventDefault();
        const at = g.generation === generation && frame?.key === g.key ? pressPoint(e) : null;
        if (at) { g.press.move(at.x, at.y); }
    }
    function onPointerUp(e) {
        const g = gesture;
        if (!g || g.id !== e.pointerId) { return; }
        gesture = null;
        e.preventDefault();
        const moved = Math.hypot(e.clientX - g.x, e.clientY - g.y);
        if (g.press) {
            g.tap = !g.dragged && moved <= TAP_SLOP;
            if (g.tap) { pendingTap = null; link.tap(null); }
            const at = g.generation === generation && canInput() && g.key === frame.key ? pressPoint(e) : null;
            if (at) { g.press.up(at.x, at.y); } else { g.press.cancel(); }
            return;
        }
        // The picture it began on must still be the one on screen.
        if (g.generation !== generation || !canInput() || g.key !== frame.key || shown.key !== g.key) { return; }
        if (moved <= TAP_SLOP) {
            pendingTap = null;
            link.tap(null);
            enqueue('tap', { x: g.at.x, y: g.at.y });
            return;
        }
        const box = frameBox();
        const scale = Math.min(box.width / frame.width, box.height / frame.height);
        const left = box.left + (box.width - frame.width * scale) / 2, top = box.top + (box.height - frame.height * scale) / 2;
        const clamp = (v, max) => Math.max(0, Math.min(max - 1, Math.floor(v)));
        enqueue('swipe', { x: g.at.x, y: g.at.y, end_x: clamp((e.clientX - left) / scale, frame.width),
            end_y: clamp((e.clientY - top) / scale, frame.height) });
    }
    function onPointerCancel(e) { if (gesture && gesture.id === e.pointerId) { endGesture(); } }

    function onScreenKey(e) {
        if (e.target !== screen && e.target !== root) { return; }
        if (!canInput() || e.isComposing || e.ctrlKey || e.altKey || e.metaKey) { return; }
        const key = e.key === 'Enter' ? 'return' : (e.key === 'Backspace' ? 'backspace' : null);
        if (!key && !/^[ -~]$/.test(e.key)) { return; }
        e.preventDefault();
        e.stopPropagation();
        if (key && e.repeat) { return; }
        if (key) { enqueue('key', { key }); } else { enqueue('type', { text: e.key }); }
    }

    function setKeys(on) {
        if (opened && !on && keysBar.contains(doc.activeElement)) { focusViewport(); }
        keysOn = on;
        keysBar.hidden = !on;
        tools.keys.setAttribute('aria-pressed', String(on));
        if (on) { keyField.focus({ preventScroll: true }); }
        else { keyMenu.hidePopover(); composing = false; }
    }

    function setNote(text) {
        keyNote.textContent = text;
        keyNote.hidden = !text;
        if (text) { keyField.setAttribute('aria-invalid', 'true'); }
        else { keyField.removeAttribute('aria-invalid'); }
    }

    function finishDraft(note) {
        sending = null;
        keyField.readOnly = false;
        if (!note) { keyField.value = ''; }
        setNote(note);
    }

    function pressFieldKey(key) {
        if (key !== 'return') {
            if (route === 'adb') { enqueue('key', { key }); }
            return;
        }
        if (composing || sending) { return; }
        const text = keyField.value;
        if (!text) {
            if (route === 'adb') { enqueue('key', { key }); }
            return;
        }
        const problem = draftProblem(text);
        if (problem) { setNote(problem); return; }
        if (!enqueue('type_draft', { text }) && keyNote.hidden) { setNote(NOTES.wait); }
    }

    function onFieldKey(e) {
        e.stopPropagation();
        if (composing || e.isComposing || e.ctrlKey || e.altKey || e.metaKey) { return; }
        if (e.key === 'Tab' && e.shiftKey) {
            if (!stop.disabled) {
                stop.focus({ preventScroll: true });
                if (doc.activeElement === stop) { e.preventDefault(); }
            }
            return;
        }
        const binding = FIELD_KEYS.find(([, name]) => name === e.key);
        if (!binding || (keyField.value && EDITS_DRAFT.has(e.key))) { return; }
        e.preventDefault();
        if (e.key === 'Enter' && e.repeat) { return; }
        pressFieldKey(binding[3]);
    }

    // ---------- wiring ----------
    devices.addEventListener('keydown', event => {
        const direction = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[event.key];
        if (!direction) return;
        const buttons = [...devices.children];
        const current = buttons.indexOf(event.target);
        if (current === -1) return;
        event.preventDefault();
        buttons[(current + direction + buttons.length) % buttons.length].click();
    });
    appPicker.addEventListener('submit', (e) => {
        e.preventDefault();
        const packageName = packageInput.value.trim();
        if (opened && !choosingApp && packageName) { selectRoute(packageName, { deliberate: true }); }
    });
    routeSwitch.addEventListener('change', () => {
        const target = appRoute?.choices.find((choice) => routeKey(choice) === routeSwitch.value);
        if (opened && !choosingApp && target) { selectRoute(appRoute.package, { target, deliberate: true }); }
    });
    const toggleControl = () => {
        watchOnly = false;
        const look = TOGGLE[mode];
        if (look) control(look.action);
    };
    toggle.addEventListener('click', toggleControl);
    takeover.addEventListener('click', toggleControl);
    watch.addEventListener('click', () => {
        watchOnly = true;
        if (mode === 'owner') control('resume');
        renderControls();
        focusViewport();
    });
    menuWatch.addEventListener('click', () => {
        controlMenu.hidePopover();
        watch.click();
    });
    stop.addEventListener('click', () => control('stop'));
    for (const key of ['back', 'home', 'recents']) { tools[key].addEventListener('click', () => enqueue('key', { key })); }
    tools.rotate.addEventListener('click', () => { if (enqueue('rotate')) { focusViewport(); } });
    tools.keys.addEventListener('click', () => setKeys(!keysOn));
    openApp.addEventListener('click', () => control('launch'));
    keysBar.addEventListener('mousedown', (e) => { if (e.target.closest('[data-key]')) { e.preventDefault(); } });
    keyRow.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' && e.repeat && e.target.closest('[data-key="return"]')) { e.preventDefault(); }
    });
    keysBar.addEventListener('click', (e) => {
        const button = e.target.closest('[data-key]');
        if (!button) { return; }
        pressFieldKey(button.dataset.key);
        if (keyMenu.contains(button)) {
            keyMenu.hidePopover();
            keyField.focus({ preventScroll: true });
        }
    });
    keyField.addEventListener('keydown', onFieldKey);
    keyField.addEventListener('keyup', (e) => e.stopPropagation());
    keyField.addEventListener('keypress', (e) => e.stopPropagation());
    keyField.addEventListener('compositionstart', () => { composing = true; });
    keyField.addEventListener('compositionend', () => { composing = false; });
    keyField.addEventListener('input', () => { if (!sending) { setNote(''); } });
    sharpen.addEventListener('click', () => changeProfile('sharp'));
    reconnect.addEventListener('click', () => {
        if (controlMenu.matches(':popover-open')) { controlMenu.hidePopover(); }
        reconnectScreen();
    });
    retry.addEventListener('click', () => {
        if (!opened) { return; }
        if (waitingToRetry()) {
            if (appRoute) { selectRoute(appRoute.package, { deliberate: true }); }
            else { choose(selected); }
        } else { phones = null; listPhones(); }
    });
    img.addEventListener('load', () => { if (!shown && img.getAttribute('src') === source) { confirm(); } });
    img.addEventListener('error', () => { if (img.getAttribute('src') === source) { forget(); renderControls(); } });
    root.addEventListener('keydown', onScreenKey);
    screen.addEventListener('pointerdown', onPointerDown);
    screen.addEventListener('pointermove', onPointerMove);
    screen.addEventListener('pointerup', onPointerUp);
    screen.addEventListener('pointercancel', onPointerCancel);
    screen.addEventListener('lostpointercapture', (e) => { if (gesture?.press && gesture.id === e.pointerId) { endGesture(); } });
    screen.addEventListener('contextmenu', (e) => e.preventDefault());
    const onPlace = () => place();

    function open(device = options.device) {
        const changed = device !== requestedDevice;
        requestedDevice = device;
        if (opened) {
            if (changed && phones !== null) { choose(listedPhone(device)); }
            return;
        }
        opened = true;
        retriedRefusal = false;
        retriedStaleView = false;
        enrollmentUnconfirmed = false;
        generation += 1;
        cover.addEventListener('change', onPlace);
        globalThis.addEventListener?.('resize', syncPhoneTitles);
        place();
        renderPicker();
        renderControls();
        if (phones === null) { listPhones(); }
        else if (device !== undefined) {
            const target = listedPhone(device);
            if (target !== selected || appRoute) { choose(target); }
            else { connectSelected(); }
        } else if (appRoute) { selectRoute(appRoute.package); }
        else if (selected) {
            setMessage('Connecting to ' + selected + '…');
            if (selected === FOLD_PHONE && !qualitySaving) { loadQuality(FOLD_PHONE); }
            attachPresence();
            tick(generation);
        }
    }

    function close({ keepalive = false } = {}) {
        if (!opened) { return; }
        opened = false;
        detachPresence();
        restart();
        retireView(keepalive);
        cover.removeEventListener('change', onPlace);
        globalThis.removeEventListener?.('resize', syncPhoneTitles);
        menu.hidePopover();
        controlMenu.hidePopover();
        link.select(false);
        renderControls();
    }

    renderPicker();
    renderControls();
    if (!root.hidden) { open(); }
    return { open, close };
}

function mountPage(host) {
    const S = window.CESite;
    const page = host.closest('.page');
    const bar = page.querySelector('.utb');
    const root = host.querySelector('#phone-view');
    const controlsMount = node('div', { id: 'phone-controls' });
    bar.classList.add('phone-topbar');
    bar.querySelector('.utb-ctl-main').closest('.split').replaceWith(controlsMount);
    const stopMount = bar.querySelector('.utb-stop');

    const blocked = document.head.querySelector('meta[name="om-self-viewer"]')?.content.split(' ') ?? [];
    let previousStatus = '';
    const view = mountPhoneView(root, {
        controlsMount, stopMount, device: phoneDevice(location),
        onDevice(name, replace) {
            const path = phonePath(name);
            if (blocked.includes(path)) {
                if (replace) location.replace(path);
                else location.assign(path);
                return false;
            }
            if (replace) history.replaceState(null, '', path);
            else pushPath(window, path);
        },
        setStatus(status, tone) {
            if (status === previousStatus) return;
            previousStatus = status;
            S.setStatus(root, { subject: 'phone', status, tone });
        },
    });
    window.addEventListener('popstate', () => {
        if (blocked.includes(location.pathname)) location.replace(location.href);
        else view.open(phoneDevice(location));
    });
    window.addEventListener('pagehide', () => view.close({ keepalive: true }));
    window.addEventListener('pageshow', event => { if (event.persisted) view.open(phoneDevice(location)); });
}

globalThis.CESite?.mount('phone', mountPage);
