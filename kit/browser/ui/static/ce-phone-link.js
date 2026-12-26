import { chinaClock } from './common.js';

const TONES = { live: ['ok', 'ok'], stale: ['stale', 'neutral'], warning: ['warn', 'warn'], offline: ['danger', 'danger'] };
const MAX_RTT_MS = 1500; // The stream's tailnet probe deadline.
const ms = value => Math.round(value) + ' ms';
const validTime = value => Number.isSafeInteger(value) && value > 0;

// The signed-in stream supplies dev's clock alongside its samples. Age the snapshot from receipt using
// the page's monotonic clock so the readings agree on devices whose wall clocks don't.
export function readPhoneLink(value, received) {
    if (!validTime(value?.started_ms) || !validTime(value.observed_ms) || value.observed_ms < value.started_ms
        || !Array.isArray(value.samples)) return null;
    const { WIN, STEP } = window.CEUI.LAT;
    const readings = new Map();
    for (const sample of value.samples.slice(-(WIN + 1))) {
        const at = sample?.at_ms, rtt = sample?.rtt_ms;
        if (validTime(at) && at >= value.started_ms && at <= value.observed_ms && at > value.observed_ms - WIN * STEP
            && (rtt === null || (Number.isFinite(rtt) && rtt >= 0 && rtt <= MAX_RTT_MS))) readings.set(at, { at, rtt });
    }
    return {
        start: value.started_ms, observed: value.observed_ms, received,
        samples: [...readings.values()].sort((a, b) => a.at - b.at),
    };
}

export function phoneLinkState(samples, now, active, offline) {
    const { STALE, OFFLINE, WARN } = window.CEUI.LAT;
    const last = samples.at(-1);
    const previous = samples.findLast(sample => sample.rtt !== null);
    if (!last && offline) return { state: 'offline', value: 'offline', note: 'No picture stream' };
    if (!active || !last || now - last.at >= STALE) {
        return previous
            ? { state: 'stale', value: 'last ' + ms(previous.rtt), note: chinaClock(previous.at) }
            : { state: 'stale', value: '—', note: 'Waiting for a reading' };
    }
    const tail = samples.slice(-OFFLINE);
    if (tail.length === OFFLINE && tail.every(sample => sample.rtt === null)) {
        return { state: 'offline', value: 'offline',
            note: previous ? 'No answer since ' + chinaClock(previous.at) : 'No replies received' };
    }
    if (last.rtt === null) return { state: 'warning', value: 'no reply', note: 'Latest reply lost' };
    if (last.rtt > WARN) return { state: 'warning', value: ms(last.rtt), note: 'Above ' + ms(WARN) };
    return { state: 'live', value: ms(last.rtt), note: 'round trip, every 2 s' };
}

function chartPaths(samples, now, span, scale, step) {
    let path = '', lost = '';
    for (let i = 0; i < samples.length; i++) {
        const sample = samples[i];
        const x = ((sample.at - (now - span)) / span * 300 - 2).toFixed(1);
        if (sample.rtt === null) {
            lost += `M${x} 100V86`;
            continue;
        }
        const y = (100 - Math.min(sample.rtt / scale, 1) * 100).toFixed(1);
        const prior = samples[i - 1], next = samples[i + 1];
        const joined = (a, b) => a && b && a.rtt !== null && b.rtt !== null && b.at - a.at < step * 1.5;
        if (joined(prior, sample)) path += `L${x} ${y}`;
        else path += `M${x} ${y}` + (joined(sample, next) ? '' : 'h0.8');
    }
    return [path, lost];
}

const svg = '<svg viewBox="0 0 300 100" preserveAspectRatio="none" aria-hidden="true" focusable="false" data-lat-svg>'
    + '<path class="lat-line" data-lat-line/><path class="lat-lost" data-lat-lost/></svg>';

export function mountPhoneLink(side, row) {
    const C = window.CEUI, { nodes } = window.CESite;
    const { STEP, WIN, STALE, WARN } = C.LAT, span = STEP * WIN;
    row.append(nodes(`<button type="button" class="lat-strip" aria-expanded="false" aria-controls="phone-link-sheet">
        <span class="lat-name">phone ↔ dev</span><span class="lat-now" data-lat-now></span>
        <span class="lat-mini">${svg}</span>${C.ic('up', 'ic-xs')}</button>`));
    const button = row.firstElementChild;
    const sheet = nodes(`<dialog class="lat-sheet phone-link-sheet" id="phone-link-sheet" aria-label="Latency, phone to dev">
        <div class="lat-sheet-h"><span class="eyebrow">Link</span>
        <button type="button" class="btn ghost ibtn" aria-label="Close the latency meter">${C.ic('close', 'ic-sm')}</button></div>
        <div data-link-sheet-meter></div></dialog>`).firstElementChild;
    row.after(sheet);
    const meter = nodes(`<section class="lat" aria-label="Latency, phone to dev">
        <div class="lat-head"><span class="lat-name">phone ↔ dev</span><span class="lat-now" data-lat-now></span>
        <span class="lat-note" data-lat-note></span></div>
        <div class="lat-plot" role="img" data-lat-plot>
          <div class="lat-y" aria-hidden="true"><span class="phone-lat-top" data-lat-ymax></span>
          <span class="phone-lat-at-warn">${WARN}</span><span class="phone-lat-zero">0</span></div>
          <div class="lat-area"><i class="lat-grid phone-lat-top"></i><i class="lat-grid phone-lat-mid"></i>
          ${svg}<i class="lat-warn phone-lat-at-warn"><span>! ${ms(WARN)}</span></i></div>
          <div class="lat-x" aria-hidden="true"><span>5 min ago</span><span>one sample every 2 s</span><span>now</span></div>
        </div>
        <dl class="lat-stats">${['median', 'p95', 'worst'].map(key =>
            `<div><dt>${key}</dt><dd data-lat-${key}></dd></div>`).join('')}<div><dt>lost</dt><dd data-lat-lostn></dd></div></dl>
        <div class="lat-screen"><span>your screen</span><span class="st" data-screen-delay></span>
        <small>tap to picture, median of the last 10</small></div>
        <p class="kit-note" data-link-history></p>
        </section>`).firstElementChild;
    const narrow = matchMedia('(max-width: 599px)');
    const reduceMotion = matchMedia('(prefers-reduced-motion: reduce)');
    const sheetMeter = sheet.querySelector('[data-link-sheet-meter]');
    const linkName = 'phone ↔ dev';
    let snapshot = null, active = false, offline = false, picture = false, timer = null, enabled = false;
    let taps = [], timing = false, tapMeasured = false;
    const screenDelay = meter.querySelector('[data-screen-delay]');
    screenDelay.closest('.lat-screen').hidden = true;
    const graphs = [button, meter].map(element => element.querySelector('[data-lat-svg]'));
    const visible = new WeakMap();
    const lastGraph = new WeakMap();
    const observer = new IntersectionObserver(entries => {
        for (const entry of entries) {
            visible.set(entry.target, entry.isIntersecting);
            if (!entry.isIntersecting) lastGraph.get(entry.target)?.animation?.cancel();
        }
        render();
    });
    for (const graph of graphs) observer.observe(graph);

    function status(container, reading) {
        const [tone, glyph] = TONES[reading.state];
        container.dataset.state = reading.state;
        if (container.dataset.glyph !== glyph) {
            container.replaceChildren(nodes(C.sgPlain(glyph)), document.createElement('b'), document.createElement('small'));
            container.dataset.glyph = glyph;
        }
        const hasUnit = reading.value.endsWith(' ms') && container.classList.contains('lat-now');
        container.querySelector('b').textContent = hasUnit ? reading.value.slice(0, -3) : reading.value;
        container.lastElementChild.textContent = hasUnit ? 'ms' : '';
        container.lastElementChild.hidden = !hasUnit;
        for (const [knownTone] of Object.values(TONES)) container.classList.toggle('t-' + knownTone, knownTone === tone);
    }

    function graph(svg, samples, at, live, scale) {
        if (!visible.get(svg)) return;
        scale ??= C.latMiniMax(samples.map(sample => sample.rtt));
        const paths = chartPaths(samples, at, span, scale, STEP);
        const prior = lastGraph.get(svg);
        if (prior?.at === at && prior.live === live && prior.paths.join() === paths.join()) return;
        prior?.animation?.cancel();
        for (const [i, key] of ['line', 'lost'].entries()) {
            const path = svg.querySelector('[data-lat-' + key + ']');
            if (path.getAttribute('d') !== paths[i]) path.setAttribute('d', paths[i]);
        }
        const animation = live && prior?.live && at > prior.at && !reduceMotion.matches
            ? svg.animate([{ transform: 'translateX(0)' }, { transform: `translateX(${-100 / WIN}%)` }],
                { duration: STEP, fill: 'forwards' }) : null;
        lastGraph.set(svg, { at, paths, live, animation });
    }

    function render() {
        if (!enabled || document.hidden) return;
        const now = snapshot ? snapshot.observed + performance.now() - snapshot.received : 0;
        const samples = snapshot?.samples.filter(sample => sample.at > now - span) ?? [];
        const reading = phoneLinkState(samples, now, active, offline);
        const values = samples.map(sample => sample.rtt);
        const last = samples.at(-1);
        const live = active && last !== undefined && now - last.at < STALE;
        const anchor = live ? last.at : now;
        const mini = narrow.matches;
        button.dataset.state = meter.dataset.state = side.dataset.linkPanel = reading.state;
        if (mini) {
            status(button.querySelector('[data-lat-now]'), reading);
            button.setAttribute('aria-label', linkName + ' ' + reading.value + '. Open the latency meter');
            graph(graphs[0], samples, anchor, live);
        }
        if (mini && !sheet.open) return;

        status(meter.querySelector('[data-lat-now]'), reading);
        const write = (selector, value) => {
            const element = meter.querySelector(selector);
            if (element.textContent !== value) element.textContent = value;
        };
        write('[data-lat-note]', reading.note);
        const stats = C.latStats(values);
        for (const key of ['median', 'p95', 'worst']) write('[data-lat-' + key + ']', stats[key] === null ? '—' : ms(stats[key]));
        write('[data-lat-lostn]', stats.lost + ' of ' + stats.n);
        const scale = Math.min(Number.MAX_VALUE, C.latMax(values));
        write('[data-lat-ymax]', String(scale));
        meter.style.setProperty('--phone-lat-warn', (WARN / scale * 100) + '%');
        meter.querySelector('[data-lat-plot]').setAttribute('aria-label',
            `${linkName} ${reading.value}. Last 5 minutes: ${stats.n} samples, ${stats.lost} lost.`);
        graph(graphs[1], samples, anchor, live, scale);
        const history = snapshot && samples.length
            ? Math.min(span, snapshot.samples.at(-1).at - snapshot.start + STEP) : 0;
        write('[data-link-history]', history >= span ? '' : history
            ? 'Collecting history · ' + Math.min(299, Math.floor(history / 1000)) + ' s of 5 min'
            : 'No link samples yet');
        const median = C.latStats(taps.map(tap => tap.ms)).median;
        const lastTap = taps.at(-1);
        const screen = !picture ? { state: 'offline', value: 'no picture' }
            : !tapMeasured ? { state: 'stale', value: '—' }
            : performance.now() - lastTap.at >= STALE ? { state: 'stale', value: 'last ' + ms(median) }
            : { state: median > WARN ? 'warning' : 'live', value: ms(median) };
        status(screenDelay, screen);
    }

    function place() {
        if (!narrow.matches && sheet.open) sheet.close();
        (narrow.matches ? sheetMeter : side).append(meter);
        render();
    }

    button.addEventListener('click', () => {
        sheet.showModal();
        button.setAttribute('aria-expanded', 'true');
        render();
    });
    sheet.querySelector('button').addEventListener('click', () => sheet.close());
    sheet.addEventListener('close', () => { button.setAttribute('aria-expanded', 'false'); });
    document.addEventListener('visibilitychange', () => {
        if (document.hidden) for (const graph of graphs) lastGraph.get(graph)?.animation?.cancel();
        else render();
    });
    narrow.addEventListener('change', place);
    place();
    return {
        select(on) {
            if (enabled === on) return;
            enabled = on;
            row.hidden = side.hidden = !on;
            clearInterval(timer);
            if (on) {
                timer = setInterval(render, STEP);
                render();
            } else {
                if (sheet.open) sheet.close();
                snapshot = null;
                active = offline = picture = timing = tapMeasured = false;
                taps = [];
                screenDelay.closest('.lat-screen').hidden = true;
            }
        },
        frame(value, isOffline = false) {
            if (!enabled) return;
            const next = readPhoneLink(value, performance.now());
            active = Boolean(next?.samples.length);
            offline = isOffline;
            if (active) snapshot = next;
            render();
        },
        picture(on, supportsTiming) {
            if (picture === on && timing === supportsTiming) return;
            picture = on;
            timing = supportsTiming;
            screenDelay.closest('.lat-screen').hidden = !timing;
            if (!timing) {
                taps = [];
                tapMeasured = false;
            }
            render();
        },
        tap(delay) {
            tapMeasured = delay !== null;
            if (tapMeasured) {
                taps.push({ at: performance.now(), ms: delay });
                if (taps.length > 10) taps.shift();
            }
            render();
        },
    };
}
