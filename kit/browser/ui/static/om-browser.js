// The Browser page adapter (renovation slice S, #785): the live desktop's controls, drawers and dialog drawn with the carried
// kit (BUILD-FIDELITY 1.4), then the viewer module (viewer.js) started on them. viewer.js stays the one controller of the
// desktop, presence, control, the drawers and the keys; this file only draws the page it works on.
//
// Security and rendering contract (BUILD-FIDELITY 2.31):
// - Every word and address below is a constant of this file. The one value from the page, the mount's props, is validated
//   here before anything is drawn.
// - Kit markup comes from window.CEUI helpers and reaches the page only through window.CESite.nodes().
// - The live values (control, activity, requests, status) are written later by viewer.js as text, never as markup.
//
// One state, once (D49): until the first controller status, the bar has one live status for the desktop connection.
// Then viewer.js reveals the control state and the separate connection details.

const C = window.CEUI;
const S = window.CESite;
const { ic } = C;

// ---- the mount's props: none are taken; anything else is refused ----
const PROPS = [];
function browserProps(element) {
    let props;
    try { props = JSON.parse(element.dataset.omProps || '{}'); } catch { throw new TypeError('the Browser mount props are not JSON'); }
    if (!props || typeof props !== 'object' || Array.isArray(props)) throw new TypeError('the Browser mount takes an object');
    for (const key of Object.keys(props)) if (!PROPS.includes(key)) throw new TypeError('the Browser mount has no prop ' + key);
    return props;
}

// ---- small builders: constant ids and words only ----
// A secondary icon button, named and with its tooltip (rendered by om-site.js for mouse, keyboard and the kit's 500 ms touch hold).
const iconBtn = (id, icon, label, more = '') =>
    `<button type="button" id="${id}" class="btn ghost ibtn" data-screen-focus aria-label="${label}" data-tip="${label}"${more}>${ic(icon, 'ic-sm')}</button>`;
const menuItem = (id, icon, label, more = '', labelId = '') =>
    `<button type="button" id="${id}" class="menu-item" data-screen-focus${more}>${ic(icon, 'ic-sm')}<span${labelId ? ` id="${labelId}"` : ''}>${label}</span></button>`;
const closeBtn = () => `<button type="button" class="btn ghost ibtn sm" data-drawer-close aria-label="Close" data-tip="Close">${ic('close', 'ic-xs')}</button>`;
const drawer = (id, title, body, sub = '') => `<section id="${id}-drawer" class="drw browser-drawer" role="dialog" aria-modal="true" aria-labelledby="${id}-title" tabindex="-1" hidden>
  <div class="drw-hd"><div><h3 id="${id}-title">${title}</h3>${sub}</div>${closeBtn()}</div>
  <div class="drw-body">${body}</div>
</section>`;

// ---- the bar: the one state, the activity, then the actions (BUILD-FIDELITY 2.4, 2.25) ----
function bar() {
    const state = `<span id="control-state" class="st p-neutral"><i id="control-state-glyph" class="sg t-neutral g-loading" aria-hidden="true"></i><span id="control-state-label" class="l-long"></span><span id="control-state-short" class="l-short"><span id="control-state-word"></span><span id="control-state-count"></span></span></span>`;
    const activity = `<div class="activity-line browser-activity" aria-live="polite"><span id="agent-activity">Browser free</span><ol id="agent-waiting" class="browser-waiting" aria-label="Agents waiting" hidden></ol></div>`;
    const zoom = `<button id="zoom-chip" type="button" class="btn ghost" data-screen-focus aria-label="Zoom 100%, back to 100%">100%</button><span id="browser-size" class="sub-note"></span>`;
    // Take control and Resume agents share one place (#526): viewer.js names which one shows in the bar's data-primary.
    const toggle = `<span class="t-sel-wrap control-actions browser-ctl"><span id="desktop-startup-status" class="browser-startup-status st" role="status">Connecting…</span><span class="split control-toggle">
      <button id="takeover" type="button" class="btn browser-state-button" data-screen-focus aria-label="Take control" data-tip="Take control" hidden><span id="takeover-label" hidden>Take control</span>${state}</button>
      <button id="resume" type="button" class="btn browser-state-button" data-keep-word data-screen-focus aria-label="Resume agents"></button>
      <button id="control-more" type="button" class="btn" data-screen-focus aria-expanded="false" aria-controls="control-pop" aria-label="More control actions" data-tip="More control actions">${ic('down', 'ic-xs')}</button>
    </span>
    <div id="control-pop" class="menu browser-pop" role="group" aria-label="Control actions" hidden>
      <p class="kit-note" data-browser-working-count>Agents · not read</p>${activity}${menuItem('hold-menu', 'lock', 'Hold control', ' aria-pressed="false" disabled', 'hold-menu-label')}
      <label class="cbx"><input id="takeover-remember" type="checkbox"><span>Don't ask again for 10 minutes</span></label></div>
    <button id="hold" type="button" class="btn" data-keep-word data-screen-focus aria-pressed="false" disabled hidden>${ic('lock', 'ic-sm')}<span id="hold-label">Hold control</span></button></span>`;
    const stop = `<button id="stop" type="button" class="btn danger" data-keep-word data-screen-focus aria-label="Stop agents">${ic('stop', 'ic-sm')}<span>Stop</span></button>`;
    const tools = `<span class="bar-tools browser-tools">${iconBtn('kbd-button', 'kbd', 'Keys', ' aria-pressed="false"')}
      <button id="passwords-open" type="button" class="btn ghost" aria-label="Passwords" aria-controls="passwords-drawer" aria-expanded="false">${ic('key', 'ic-sm')}<span id="passwords-badge">Passwords</span></button></span>`;
    const more = `<div id="more-menu" class="menu browser-menu" role="group" aria-label="More browser controls" hidden>
      <span class="eyebrow" id="more-view">View</span>
      ${menuItem('reconnect', 'refresh', 'Reconnect')}
      ${menuItem('scale-toggle', 'zoom', 'Actual size', '', 'scale-label')}
      ${menuItem('full-toggle', 'screen', 'Full screen', '', 'full-label')}
      ${menuItem('bar-pin', 'up', 'Unpin bar', ' aria-pressed="true"', 'bar-pin-label')}
      ${menuItem('kbd-toggle', 'kbd', 'Keyboard', ' aria-pressed="false" hidden')}
      <div class="menu-sep" role="separator"></div>
      <span class="eyebrow" id="more-tools">Tools</span>
      ${menuItem('files-open', 'file', 'Files')}
      ${menuItem('details-open', 'sys', 'Connection details')}
      ${menuItem('help-open', 'steps', 'Control help')}
      <div class="menu-sep" role="separator"></div>
      <span class="eyebrow" id="more-site">Site</span>
      <div class="browser-site-links" data-more-site-links role="menu" aria-label="More"></div>
    </div>`;
    const view = `<span class="t-sel-wrap"><button id="more-toggle" type="button" class="btn ghost utb-more"
      data-screen-focus aria-label="More" aria-expanded="false" aria-controls="more-menu">${ic('more')}<span class="lbl">More</span></button>${more}</span>`;
    return `<div id="viewer-bar" class="sub-bar browser-bar" role="group" aria-label="Browser controls" data-viewer-kit>
      ${zoom}
      <div class="sub-spacer"></div>${toggle}${stop}${tools}${view}</div>`;
}

// ---- the desktop, the dialog that asks before taking over, the requests and the notices ----
function stage() {
    const screen = `<div class="br-canvas browser-canvas"><section id="screen-wrap" class="browser-screen" aria-label="The browser's desktop">
      <div id="screen"></div>
      <div id="viewer-frame" class="browser-frame" data-tone="watch" aria-hidden="true"></div>
      <div id="screen-msg" class="empty browser-msg"><span class="eg">${ic('globe')}</span><b>The desktop appears here</b><span data-msg-detail>Nothing to do; it opens by itself.</span></div>
    </section></div>`;
    const handle = `<button id="bar-handle" type="button" class="btn ghost sm browser-handle" data-screen-focus hidden aria-label="Show browser controls" aria-controls="viewer-bar" aria-expanded="false">${ic('down', 'ic-xs')}</button>`;
    const requests = `<section id="control-requests" class="browser-requests" aria-label="Requests for the browser" aria-live="polite" hidden></section>`;
    const takeover = `<div id="takeover-overlay" class="browser-modal" hidden><div class="scrim"></div>
      <section class="dlg" role="alertdialog" aria-modal="true" aria-labelledby="takeover-title" aria-describedby="takeover-message takeover-key-hint">
        <h3 id="takeover-title">Take over the browser?</h3>
        <p id="takeover-message"></p>
        <div class="dlg-acts">
          <button id="takeover-confirm" type="button" class="btn pri" data-screen-focus>${ic('hand', 'ic-sm')}<span>Take over</span></button>
          <button id="takeover-watch" type="button" class="btn" data-screen-focus>Watch only</button>
          <button id="takeover-cancel" type="button" class="btn ghost" data-screen-focus>Cancel</button>
          <button id="takeover-stop" type="button" class="btn danger" data-keep-word data-screen-focus>${ic('stop', 'ic-sm')}<span>Stop agents</span></button>
        </div>
        <p id="takeover-key-hint" class="vh">Enter takes over. Escape cancels. The gesture that opened this prompt is dropped. Use More control actions to remember your choice for 10 minutes.</p>
      </section></div>`;
    const toasts = `<div id="viewer-toasts" class="browser-toasts" role="region" aria-label="Notifications">
      <div id="banner" class="toast browser-banner" role="alert" hidden></div>
      <div id="idle-notice" class="toast" hidden><span id="idle-countdown"></span><button id="idle-cancel" type="button" class="btn sm" data-screen-focus>Keep control</button></div>
      <div id="release-notice" class="toast" hidden><span id="release-countdown"></span></div>
    </div>`;
    return screen + handle + requests + takeover + toasts;
}

// ---- the four drawers: they take their own room beside the desktop, or under it on narrow screens ----
function drawers(license) {
    const need = (id, href, title, go) => `<a id="pw-needs-${id}" class="lrow pm-count-link" href="${C.url(href)}"><span class="lrow-main"><span class="lrow-t pm-count-title">${title}</span>${id === 'waits' ? '<span class="lrow-m pm-count-sub" hidden></span>' : ''}</span><span class="lrow-end"><span class="badge pm-count-badge">0</span><span>${go}</span></span></a>`;
    const passwords = drawer('passwords', 'Passwords · quick fill', `
      <div class="code-row browser-find" role="search"><input id="pw-q" class="inp" type="search" placeholder="Find: site, label or username" aria-label="Find accounts: site, label, service or username" autocomplete="off" spellcheck="false" autocapitalize="off" enterkeyhint="go"><button id="pw-q-clear" type="button" class="btn ghost ibtn" aria-label="Clear the search" data-tip="Clear the search">${ic('close', 'ic-sm')}</button></div>
      <div id="pw-status" role="status"></div>
      <div id="pw-quick" class="browser-quick"></div>
      <nav id="pw-needs" class="lrow-list" aria-label="On the Passwords page"><span class="eyebrow">On the Passwords page</span>
        ${need('waits', '/passwords/sign-ins', 'Sign-in waits', 'Answer')}${need('offers', '/passwords/to-save', 'Logins to save', 'Review')}${need('certs', '/passwords/certificates', 'Certificate warnings', 'Review')}
      </nav>
      <div class="browser-drawer-foot"><p id="pw-hint" class="kit-note">Enter fills the top match · Esc closes</p><a class="btn ghost sm" href="${C.url('/passwords/vault')}">All accounts</a></div>`,
    '<div id="pw-context" class="sub" hidden></div><div id="pw-match-count" class="sub" hidden></div>');
    const files = drawer('files', 'Files', '<div id="files-root" class="browser-files"></div>');
    const details = drawer('details', 'Connection details', `<p id="conn-state" class="kit-note" role="status"></p>
      <dl id="status-list" class="kv-grid"></dl>
      <details class="disc"><summary>Everything the controller reported</summary><pre id="status-raw" class="code-view"></pre></details>`);
    const help = drawer('help', 'Control help', `
      <p>Click, tap or press a key on the desktop to take control. While an agent is working, confirm Take over first;
        that first gesture is dropped. Watch only ignores desktop input until you choose Take over. Watching, hovering
        and scrolling take no control. A canceled touch, drag or longpress while watching takes no control.</p>
      <p>Resume agents when done. Ordinary control also resumes after 10 seconds disconnected, 3 seconds hidden or with
        focus outside the desktop, or 5 minutes without viewport input. Passwords, Files, Connection details and this
        help count as outside the desktop; the phone keyboard field and key bar count as the desktop. Control and view
        buttons keep screen focus. Use Hold control for longer drawer work.</p>
      <p>A typed or filled password in progress, or Look/Fill in Fill a login, gives 120 seconds from absence start;
        an unknown password check keeps that bounded grace too. Ordinary Passwords or Files work gets no password
        extension. The last 30 idle seconds show Keep control. Returning within absence grace cancels the handoff.</p>
      <p>A silent connection loss is detected within 15 seconds, then grace runs: normally 25 seconds from the last
        report, or 135 seconds with password grace. A background reconnect does not count as returning.</p>
      <p>Hold control lasts until Unpin control or Resume agents. Stop agents stays stopped until Resume agents.
        A request changes no control until you answer. In 1 minute shows a countdown; Hold, Stop or Keep control cancels it.</p>
      <p class="kit-note">Desktop viewer: <a href="${C.url(license)}">noVNC 1.7.0</a> (MPL-2.0).</p>`);
    return `<div id="drawer-layer" class="browser-drawers" hidden>${passwords}${files}${details}${help}</div>`;
}

// ---- the key row for touch screens, and the field that takes the phone keyboard ----
function keys() {
    const key = (k, word, label = '') => `<button type="button" class="btn" data-key="${k}"${label ? ` aria-label="${label}"` : ''}>${word}</button>`;
    const mod = (k, word) => `<button type="button" class="btn" data-mod="${k}" aria-pressed="false">${word}</button>`;
    return `<div id="kbd-bar" class="tbar browser-keys" role="toolbar" aria-label="Keys" hidden>
      ${key('Escape', 'Esc')}${key('Tab', 'Tab')}${mod('Control_L', 'Ctrl')}${mod('Alt_L', 'Alt')}
      ${key('Left', '←', 'Left')}${key('Up', '↑', 'Up')}${key('Down', '↓', 'Down')}${key('Right', '→', 'Right')}
      ${key('BackSpace', 'Bksp', 'Backspace')}${key('Return', 'Enter')}
    </div>
    <textarea id="kbd-input" class="browser-kbd-input" aria-hidden="true" tabindex="-1" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false"></textarea>
    <span id="control-announcement" class="vh" role="status"></span>`;
}

async function render(element) {
    browserProps(element);
    const main = element.querySelector('#main');
    if (!main) throw new Error('the Browser mount has no main region');
    const license = new URL('../novnc/LICENSE.txt', import.meta.url).pathname;
    main.replaceChildren(S.nodes(`<a class="btn browser-skip" href="#screen">Skip to the desktop</a><h1 class="vh">OM Browser</h1>`
        + bar() + stage() + drawers(license) + keys()));
    const root = main.closest('[data-page-root]');
    const shared = root.querySelector('.utb');
    shared.id = 'browser-topbar';
    shared.querySelector('.utb-status').setAttribute('aria-hidden', 'true');
    shared.querySelector('.utb-ctl-main').closest('.split').replaceWith(main.querySelector('.browser-ctl'));
    shared.querySelector('.utb-stop').replaceWith(main.querySelector('#stop'));
    shared.querySelector('.utb-more').closest('.t-sel-wrap')
        .replaceWith(main.querySelector('#more-toggle').closest('.t-sel-wrap'));
    const page = main.closest('.page');
    const siteLinks = shared.querySelector('#more-menu [data-more-site-links]');
    if (siteLinks && page && typeof S.buildMoreLinks === 'function') {
        siteLinks.replaceChildren(S.buildMoreLinks(page));
    }
    try {
        await import('./viewer.js');
    } catch (error) {
        // The page stays readable and says what failed; the controls stay drawn and inert without their controller.
        const msg = main.querySelector('#screen-msg');
        msg.replaceChildren(S.nodes(`<span class="eg">${ic('globe')}</span><b>The viewer did not start</b><span>Reload the page to try again.</span>`));
        msg.hidden = false;
        shared.querySelector('#desktop-startup-status').hidden = true;
        main.querySelector('#viewer-bar').inert = true;
        console.error('the Browser viewer did not start', error);
    }
}

window.CESite.mount('browser', render);
