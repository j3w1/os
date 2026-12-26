export const AGENTS_CONTROL = 'Agents have control';

export function controlCountdown(presence, elapsed = 0) {
    const remaining = typeof presence.release_in_s === 'number'
        ? Math.max(0, Math.ceil(presence.release_in_s - elapsed / 1000)) : null;
    const releasing = presence.release_reason && presence.release_reason !== 'idle' && remaining !== null;
    const text = releasing ? 'Releasing in ' + remaining + ' s'
        + (presence.password_check_pending ? ' (checking password)' : presence.password_grace ? ' (password grace)' : '') : '';
    return { remaining, text };
}

export function handbackCue(mode, presence, elapsed) {
    return mode === 'owner' ? controlCountdown(presence, elapsed).text : '';
}

// A single transient hint belongs to the live picture and never consumes its input.
export function mountControlHint(screen, eligible, layer = screen) {
    const doc = screen.ownerDocument;
    const hint = doc.createElement('div');
    hint.className = 'toast warning live-control-hint';
    hint.setAttribute('role', 'status');
    hint.hidden = true;
    layer.append(hint);
    const position = hint.style;
    let press = null;
    let timer;
    function clear() {
        clearTimeout(timer);
        press = null;
        hint.hidden = true;
        hint.textContent = '';
    }
    const moved = event => Math.hypot(event.clientX - press.x, event.clientY - press.y) > 10;
    doc.addEventListener('pointerdown', event => {
        if (press) press = null;
        if (!event.isTrusted || !event.isPrimary || event.button !== 0
            || !screen.contains(event.target) || !eligible(event)) return;
        press = { id: event.pointerId, x: event.clientX, y: event.clientY, at: event.timeStamp };
    }, true);
    doc.addEventListener('pointermove', event => {
        if (press?.id === event.pointerId && moved(event)) press = null;
    }, true);
    doc.addEventListener('pointercancel', event => {
        if (press?.id === event.pointerId) press = null;
    }, true);
    doc.addEventListener('pointerup', event => {
        if (press?.id !== event.pointerId) return;
        const tap = !moved(event) && event.timeStamp - press.at < 500 && eligible(event);
        const { x, y } = press;
        press = null;
        if (!tap) return;
        clearTimeout(timer);
        position.setProperty('--hint-x', x + 'px');
        position.setProperty('--hint-y', y + 'px');
        hint.textContent = AGENTS_CONTROL;
        hint.hidden = false;
        timer = setTimeout(clear, 2000);
    }, true);
    doc.defaultView.addEventListener('pagehide', clear);
    return clear;
}

// Presence carries event words and booleans only. The authenticated WebSocket creates the viewer identity.
// Device times, keys, coordinates and password values never enter these messages.
export function startPresence(onConnection, onFailure, { path = '/ws/presence', active = () => true,
    inputScope = null, trackActivity = false, onChange = () => {}, onStatus = () => {} } = {}) {
    let socket = null;
    let seq = 0;
    let retry = null;
    let leaving = false;
    let pageFocused = document.hasFocus();
    let outsideInput = false;
    let present = false;
    let lastActivity = -Infinity;
    const pending = new Map();
    const listeners = new AbortController();
    const listen = (target, type, listener, capture = false) =>
        target.addEventListener(type, listener, { capture, signal: listeners.signal });
    const state = () => {
        const visible = document.visibilityState === 'visible' && active();
        return { visible, focused: visible && pageFocused && document.hasFocus() };
    };
    // The desktop can stop receiving gestures while its viewer still owns control.
    const inputTarget = (node) => Boolean(node && inputScope && (inputScope.screen?.contains(node)
        || node === inputScope.keyboard || inputScope.keyboardBar?.contains(node)));
    const focused = () => state().focused && (!inputScope || (!outsideInput && inputTarget(document.activeElement)));
    function changed(event) {
        if (event) { send(event); }
        const current = focused();
        if (current !== present) { present = current; onChange(current); }
    }
    function ended() {
        for (const item of pending.values()) { clearTimeout(item.timer); item.reject(new Error('presence ended')); }
        pending.clear();
        onConnection(false);
    }
    function send(event, wait = false) {
        if (!socket || socket.readyState !== 1) { return wait ? Promise.reject(new Error('presence unavailable')) : null; }
        const id = ++seq;
        let answer = null;
        if (wait) {
            answer = new Promise((resolve, reject) => {
                const timer = setTimeout(() => { pending.delete(id); reject(new Error('takeover timed out')); }, 10000);
                pending.set(id, { resolve, reject, timer });
            });
        }
        socket.send(JSON.stringify({ seq: id, event, ...state() }));
        return answer;
    }
    function open() {
        clearTimeout(retry);
        leaving = false;
        const s = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + path);
        socket = s;
        s.addEventListener('open', () => {
            if (s !== socket) { return; }
            // The first focus event inside an already focused viewer is not a return to it.
            present = focused();
            send('hello');
            onConnection(true);
        });
        s.addEventListener('message', (e) => {
            if (s !== socket) { return; }
            try {
                const doc = JSON.parse(e.data);
                const item = pending.get(doc.seq);
                if (doc.presence && typeof doc.mode === 'string') { onStatus(doc); }
                else if (item) {
                    pending.delete(doc.seq); clearTimeout(item.timer);
                    if (doc.ok) { item.resolve(doc); } else {
                        const error = new Error(doc.code || 'takeover refused');
                        error.code = doc.code; item.reject(error);
                    }
                }
            } catch (e) { onFailure(); }
        });
        s.addEventListener('close', () => {
            if (s !== socket) { return; }
            socket = null; ended();
            if (!leaving) { retry = setTimeout(open, 1000); }
        });
    }
    const heartbeat = setInterval(() => send('heartbeat'), 5000);
    listen(window, 'focus', () => { pageFocused = true; changed('focus'); });
    listen(window, 'blur', () => { pageFocused = false; changed('blur'); });
    listen(document, 'focusin', () => { outsideInput = false; changed('focus'); });
    if (inputScope) {
        listen(document, 'focusout', (event) => {
            if (!inputTarget(event.relatedTarget)) { outsideInput = true; changed(); }
        });
    }
    if (trackActivity || inputScope) {
        for (const type of ['pointerdown', 'mousedown', 'touchstart', 'keydown', 'input']) {
            listen(document, type, (e) => {
                if (!e.isTrusted) { return; }
                if (inputScope && !inputTarget(e.target)) {
                    // The real noVNC capture overlay stands in for the canvas.
                    if (inputTarget(document.captureElement) && e.target === document.getElementById('noVNC_mouse_capture_elem')) { return; }
                    if (e.target?.closest?.('[data-screen-focus]')) { return; }
                    outsideInput = true;
                    changed();
                    return;
                }
                const now = performance.now();
                if (trackActivity && now - lastActivity >= 1000 && state().focused) {
                    lastActivity = now;
                    send('activity');
                }
            }, true);
        }
    }
    listen(document, 'visibilitychange', () => changed('visibility'));
    listen(window, 'pagehide', () => {
        leaving = true; clearTimeout(retry); send('pagehide');
        present = false; onChange(false);
        if (socket) { socket.close(); }
        ended();
    });
    listen(window, 'pageshow', () => { if (leaving) { open(); } });
    open();
    return { report: (event) => send(event), input: (confirmed = false) => send(confirmed ? 'input_confirmed' : 'input', true),
        focused,
        screenInput: () => { outsideInput = false; pageFocused = document.hasFocus(); changed('focus'); },
        scopeChanged: () => changed('visibility'),
        cancelIdle: () => send('cancel_idle', true), ready: () => Boolean(socket && socket.readyState === 1),
        pause: () => { leaving = true; clearTimeout(retry); if (socket) { socket.close(); } ended(); },
        resume: () => { if (leaving || !socket) { open(); } },
        stop: () => {
            leaving = true; listeners.abort(); clearTimeout(retry); clearInterval(heartbeat);
            const old = socket; socket = null; if (old) { old.close(); }
            ended();
        } };
}

// Queue noVNC's translated key/button operations, including a quick gesture's release, until the controller
// acknowledges takeover. This avoids replaying synthetic DOM events. The server
// still checks every RFB message. A failed/stale takeover discards the entire bounded queue.
export class FirstInput {
    constructor({ take, valid, owned, inputFocused = () => true, grant, failed, release = () => {} }) {
        Object.assign(this, { take, valid, owned, inputFocused, grant, failed, release });
        this.pending = null;
        this.epoch = 0;
        this.keys = new Map();            // keys already sent, independent of any reserved gesture
        this.sentPointer = null;          // last position and mask actually forwarded with a button down
    }
    attach(rfb) {
        this.cancel();
        this.rfb = rfb;
        this.keys.clear();
        this.sentPointer = null;
        for (const name of ['sendKey', '_sendMouse']) {
            const raw = rfb[name].bind(rfb);
            const send = (...args) => {
                raw(...args);
                if (name === 'sendKey' && !rfb.viewOnly) {
                    const key = args[1] ?? args[0];
                    if (args[2] === true) { this.keys.set(key, args); }
                    else if (args[2] === false) { this.keys.delete(key); }
                } else if (name === '_sendMouse' && !rfb.viewOnly) {
                    this.sentPointer = args[2] ? args : null;
                }
            };
            if (name === 'sendKey') { this.sendKey = send; }
            else { this.sendMouse = send; }
            rfb[name] = (...args) => {
                if (this.rfb !== rfb) { return; }
                const key = name === 'sendKey' ? args[1] ?? args[0] : null;
                // An earlier press already reached the desktop. Its release belongs to that press,
                // even during cancellation/reset or after hand-back (the relay's HeldKeys permits it).
                if (name === 'sendKey' && args[2] === false && this.keys.has(key)) {
                    send(...args);
                    if (!this.pending?.keys.get(key)) { return; }
                    // A new reserved press of this same key also needs its own release after replay.
                }
                if (this.resetting || this.dropping) { return; }
                if (this.pending) {
                    if (this.enqueue(() => send(...args)) && name === 'sendKey') {
                        this.pending.keys.set(key, args[2]);
                    }
                } else if (this.owned() && (name !== '_sendMouse' || this.inputFocused())) { send(...args); }
            };
        }
    }
    enqueue(send) {
        if (this.pending.queue.length >= 512) {
            // Drop the remaining synchronous translation after overflow, even if cancel restores control.
            this.dropping = true;
            queueMicrotask(() => { this.dropping = false; });
            this.cancel(); this.failed(); return false;
        }
        this.pending.queue.push(send);
        return true;
    }
    afterReplay(send) {
        if (this.pending) { this.enqueue(send); }
        else if (!this.dropping) { send(); }
    }
    releasePointer() {
        const rfb = this.rfb;
        if (!rfb) { return; }
        // Pinned noVNC 1.7.0 stores the pending mouse move and button mask in these fields.
        clearTimeout(rfb._mouseMoveTimer);
        rfb._mouseMoveTimer = null;
        rfb._mouseButtonMask = 0;
        if (this.sentPointer) {
            const [x, y] = this.sentPointer;
            this.sentPointer = null;
            this.sendMouse(x, y, 0);
        }
    }
    releaseKeys() {
        const held = this.keys.size > 0;
        for (const [key, args] of this.keys) {
            const [keysym, code] = args;
            // Keep a new reserved press of the same hardware key in noVNC's local keyboard state.
            if (code && !this.pending?.keys.get(key) && this.rfb?._keyboard?._keyDownList) {
                delete this.rfb._keyboard._keyDownList[code];
            }
            this.sendKey(keysym, code, false);
        }
        return held;
    }
    status(has, epoch, resuming, mode, preserveReservation = false) {
        this.epoch = Math.max(this.epoch, epoch || 0);
        // A control event retires an unrequested reservation. A return's HTTP refresh may instead
        // describe the hand-back BEFORE this same first gesture: retain its reservation/request,
        // while still advancing the epoch fence. Its own ACK must be current before any replay.
        // Same-epoch owner status also keeps a returning press until its release and own ACK.
        if (this.pending && ((has && !this.pending.requested && !preserveReservation &&
            !(this.pending.confirm && epoch === this.pending.epoch)) ||
            (!has && mode !== 'owner' && mode !== 'stopped' && epoch > this.pending.epoch && !preserveReservation) || resuming)) {
            this.cancel();
        }
    }
    begin(deferred = false, confirm = false) {
        if (this.pending || this.dropping || (this.owned() && !confirm) || !this.rfb || !this.valid()) { return null; }
        const rfb = this.rfb;
        const attempt = { rfb, epoch: this.epoch, queue: [], keys: new Map(), confirm: confirm && this.owned() };
        this.pending = attempt;
        rfb.viewOnly = false;               // noVNC translates this gesture; the wrappers above hold its output
        if (!deferred) { this.complete(); }
        return attempt;
    }
    complete(attempt = this.pending) {
        // Pointer recognition calls this only on completion. Cancel/move can discard its bounded
        // translation before any takeover request exists; a stale release cannot complete a newer attempt.
        if (!attempt || this.pending !== attempt || attempt.requested) { return; }
        attempt.requested = true;
        const rfb = attempt.rfb;
        Promise.resolve().then(() => this.pending === attempt && this.valid() ? this.take() : null).then((answer) => {
            if (this.pending !== attempt) { return; }
            if (!answer || !answer.owner_has_control || answer.epoch < this.epoch || !this.valid() || this.rfb !== rfb) {
                this.cancel(); return;
            }
            this.epoch = answer.epoch;
            this.grant(answer.epoch);      // retire earlier-period keys BEFORE replaying this gesture
            this.pending = null;
            for (const send of attempt.queue) { send(); }
            attempt.queue.length = 0;
        }).catch((error) => {
            if (this.pending === attempt) { this.cancel(); this.failed(error); }
        });
    }
    cancel() {
        const attempt = this.pending;
        if (!attempt) { return; }
        // A dropped gesture must still release earlier confirmed keys/latches, even if its
        // refresh and ACK never arrive. releaseKeys distinguishes them from this attempt's keys.
        this.resetting = true;
        this.release();
        this.pending = null;
        attempt.queue.length = 0;
        const rfb = attempt.rfb;
        // These keys/buttons never reached the desktop; do not leave their local state latched for a later try.
        // Release any earlier confirmed hardware presses before viewOnly suppresses noVNC's key-ups.
        if (rfb._keyboard && typeof rfb._keyboard._allKeysUp === 'function') { rfb._keyboard._allKeysUp(); }
        rfb.viewOnly = true;
        clearTimeout(rfb._mouseMoveTimer);
        rfb._mouseMoveTimer = null;
        rfb._mouseButtonMask = 0;
        this.resetting = false;
        // An events-socket status can have confirmed newer owner/Stop control while this older request
        // was pending. Discard its gesture, but restore that current input mode for the NEXT gesture.
        // In particular a stale refusal/timeout cannot turn confirmed Stop/Hold into an unusable viewer.
        rfb.viewOnly = this.rfb !== rfb || !this.owned();
    }
}
