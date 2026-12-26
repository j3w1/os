'use strict';
// Password Manager content script, one per http(s) frame. It finds login forms, reports submissions of a
// password the person typed and what follows them, and in the top frame says that a login that worked waits to
// be saved in the private viewer's Password Manager panel. It fills nothing and never receives a value: the owner
// fills logins from that panel, through the controller. A typed password lives only in the page's field and, for
// one message, on its way to the worker. Nothing is written to the console.

(() => {
  if (globalThis.__cePasswordManagerLoaded) return;
  globalThis.__cePasswordManagerLoaded = true;

  const F = globalThis.CEPMFields;
  const C = globalThis.CEPMCommon;
  const WATCH_MS = 15000;
  // A code or a person's step after the password: the time the watch then gives the login (lib/offers.js too).
  const CHALLENGE_MS = 180000;
  const WATCH_EVERY = 300;
  // How long the form must stay gone, with no code or person's step in its place, to count as gone: a
  // single-page app may show a spinner for a few seconds before its code step.
  const FORM_GONE_MS = 4000;
  const SUBMIT_WORDS = /\b(log ?in|log ?on|sign ?in|sign ?on|continue|next|submit|verify|weiter|anmelden|entrar|connexion|se connecter|iniciar|acceder)\b/i;
  // A form's named inputs shadow its own properties (an input named "elements" or "method" replaces
  // form.elements or form.method), so those are read through the prototype.
  const FORM_ELEMENTS = Object.getOwnPropertyDescriptor(HTMLFormElement.prototype, 'elements').get;

  const state = {
    prompt: null,
    typed: new WeakSet(),      // fields a person typed or pasted into: only their passwords are offered
    lastSubmit: null,
    watch: null,
  };

  // ---------- the page ----------

  function composedTarget(e) {
    const path = e.composedPath ? e.composedPath() : [];
    return path.length ? path[0] : e.target;
  }

  function isOurs(node) {
    return !!state.prompt && node === state.prompt.host;
  }

  function isVisible(el) {
    if (!el || !el.isConnected) return false;
    if (typeof el.checkVisibility === 'function' && !el.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })) {
      return false;
    }
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    // Fields parked far off-screen are honeypots or leftovers, not what the person sees.
    return r.right > 0 && r.bottom + window.scrollY > 0
      && r.left < Math.max(window.innerWidth, document.documentElement.scrollWidth);
  }

  function labelText(el) {
    const parts = [];
    for (const l of el.labels || []) parts.push(l.textContent || '');
    const by = el.getAttribute('aria-labelledby');
    if (by) {
      for (const id of by.split(/\s+/)) {
        const t = el.getRootNode().getElementById ? el.getRootNode().getElementById(id) : null;
        if (t) parts.push(t.textContent || '');
      }
    }
    return parts.join(' ').replace(/\s+/g, ' ').trim().slice(0, 120);
  }

  function describe(el) {
    return {
      type: el.type, name: el.getAttribute('name') || '', id: el.id || '',
      autocomplete: el.getAttribute('autocomplete') || '', placeholder: el.getAttribute('placeholder') || '',
      ariaLabel: el.getAttribute('aria-label') || '', label: labelText(el),
      visible: isVisible(el), disabled: el.disabled, readOnly: el.readOnly,
      inputMode: el.getAttribute('inputmode') || '', maxLength: el.maxLength,
    };
  }

  function formInputs(form) {
    return [...FORM_ELEMENTS.call(form)].filter((x) => x instanceof HTMLInputElement);
  }

  // The form an input belongs to, or the form-less inputs of its document or shadow root.
  function groupOf(el) {
    if (!(el instanceof HTMLInputElement)) return null;
    const container = el.form || el.getRootNode();
    const inputs = el.form ? formInputs(el.form) : [...container.querySelectorAll('input')].filter((x) => !x.form);
    return classify(container, inputs);
  }

  function classify(container, inputs) {
    const descs = inputs.map(describe);
    const g = F.classifyGroup(descs);
    return {
      container, inputs, descs, kind: g.kind,
      usernameEl: g.username === null ? null : inputs[g.username],
      passwordEl: g.password === null ? null : inputs[g.password],
      hiddenUsernameEl: g.hiddenUsername === null ? null : inputs[g.hiddenUsername],
    };
  }

  function signatureOf(g) {
    const form = g.container instanceof HTMLFormElement ? g.container : null;
    let action = '';
    if (form) {
      try {
        action = new URL(Element.prototype.getAttribute.call(form, 'action') || '', location.href).pathname;
      } catch (e) {
        action = '';
      }
    }
    const method = form ? Element.prototype.getAttribute.call(form, 'method') || 'get' : 'none';
    return F.formSignature({ method, action,
                             fields: g.descs.filter((d) => d.visible).map((d) => ({ type: d.type, name: d.name, id: d.id, autocomplete: d.autocomplete })) });
  }

  function send(msg) {
    try {
      return chrome.runtime.sendMessage(msg).catch(() => ({ ok: false, code: 'unavailable' }));
    } catch (e) {
      return Promise.resolve({ ok: false, code: 'unavailable' });
    }
  }

  // ---------- the prompt's look ----------

  const STYLE = `
    :host { all: initial; }
    .box { font: 13px/1.35 system-ui, -apple-system, "Segoe UI", sans-serif; color: #1d1d1f; background: #fff;
           border: 1px solid #c7c7cc; border-radius: 8px; box-shadow: 0 6px 24px rgba(0,0,0,.18);
           min-width: 220px; max-width: 360px; overflow: hidden; }
    .head { padding: 6px 10px; font-size: 11px; letter-spacing: .02em; color: #6e6e73; background: #f5f5f7;
            border-bottom: 1px solid #e5e5ea; }
    .note { padding: 7px 10px; color: #6e6e73; }
    .row { display: flex; flex-wrap: wrap; gap: 6px; padding: 8px 10px 10px; }
    .btn { all: unset; padding: 5px 10px; border-radius: 6px; border: 1px solid #c7c7cc; cursor: pointer; font-size: 12px; }
    @media (prefers-color-scheme: dark) {
      .box { color: #f5f5f7; background: #2c2c2e; border-color: #48484a; }
      .head { color: #aeaeb2; background: #232325; border-color: #3a3a3c; }
      .note { color: #aeaeb2; }
      .btn { border-color: #636366; }
    }`;

  function makeHost() {
    const host = document.createElement('ce-password-manager');
    const root = host.attachShadow({ mode: 'closed' });
    const style = document.createElement('style');
    style.textContent = STYLE;
    root.appendChild(style);
    if (typeof host.showPopover === 'function') host.setAttribute('popover', 'manual');
    return { host, root };
  }

  function place(host, x, y) {
    host.style.cssText = 'all: initial !important; position: fixed !important; inset: auto !important; '
      + 'top: ' + Math.round(y) + 'px !important; left: ' + Math.round(x) + 'px !important; margin: 0 !important; '
      + 'padding: 0 !important; border: 0 !important; background: transparent !important; overflow: visible !important; '
      + 'display: block !important; z-index: 2147483647 !important; width: auto !important; height: auto !important; '
      + 'max-width: none !important; max-height: none !important;';
  }

  function show(host) {
    (document.body || document.documentElement).appendChild(host);
    if (typeof host.showPopover === 'function') {
      try {
        host.showPopover();
      } catch (e) {
        // not in the top layer; the fixed position still shows it
      }
    }
  }

  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  }

  // ---------- after a submission ----------

  function textOf(node) {
    return (node.textContent || '').replace(/\s+/g, ' ').trim();
  }

  // Error indicators near the form (`scope`), and live regions and alerts anywhere in the document.
  function errorElements(scope, strict) {
    const out = [];
    if (!scope) return out;
    const nodes = new Set(document.querySelectorAll('[role=alert],[aria-live]'));
    let n = 0;
    for (const node of scope.querySelectorAll('[role=alert],[aria-live],[class],[id],p,small,span,li')) {
      if (++n > 4000) break;
      nodes.add(node);
    }
    for (const node of nodes) {
      if (isOurs(node) || node.childElementCount > 4) continue;
      const text = textOf(node);
      if (text.length < 2 || text.length > 300) continue;
      const d = { role: node.getAttribute('role'), ariaLive: node.getAttribute('aria-live'),
                  className: typeof node.className === 'string' ? node.className : '', id: node.id, text,
                  visible: isVisible(node) };
      if (F.isErrorIndicator(d, strict)) out.push({ node, text });
    }
    return out;
  }

  function invalidField(g) {
    return [g.usernameEl, g.passwordEl].some((x) => x && x.getAttribute('aria-invalid') === 'true');
  }

  function visiblePassword(scope) {
    for (const input of (scope || document).querySelectorAll('input')) {
      const role = F.classifyField(describe(input)).role;
      if (role === 'password' && isVisible(input)) return true;
    }
    return false;
  }

  // What the login still asks of the person after a submission: a one-time code ('code': a code field,
  // or a row of one-character boxes), or a step only a person can do ('captcha', 'passkey',
  // 'device_approval'); null when the page shows none. Only what is visible counts.
  function challenge() {
    let boxes = 0;
    for (const input of document.querySelectorAll('input')) {
      if (!isVisible(input)) continue;
      const d = describe(input);
      if (F.isCodeField(d)) return 'code';
      if (input.maxLength === 1 && ['text', 'tel', 'number', 'password', ''].includes(String(d.type || '').toLowerCase())) boxes += 1;
    }
    if (boxes >= 4) return 'code';
    const frames = [...document.querySelectorAll('iframe')].filter(isVisible).map((f) => f.src || '');
    return F.humanStep({ text: (document.body && document.body.innerText) || '', frames });
  }

  function stopWatch() {
    if (state.watch) clearInterval(state.watch.timer);
    state.watch = null;
  }

  // Watch this document after a submission: a new visible error is a failure, the password field
  // going away without one a success, unless a code or a person's step took its place: then the watch
  // goes on (longer) until that is gone too. A navigation ends the document and the worker judges the next.
  function watchAfterSubmit(g) {
    stopWatch();
    let scope = g.container instanceof HTMLFormElement ? g.container : document.body;
    for (let i = 0; i < 3 && scope && scope.parentElement && scope !== document.body; i++) scope = scope.parentElement;
    const before = new Map(errorElements(scope, false).map((e) => [e.node, e.text]));
    const invalidBefore = invalidField(g);
    const w = { until: Date.now() + WATCH_MS, goneSince: null, challenged: false };
    w.timer = setInterval(() => {
      const now = Date.now();
      if (now > w.until) {
        stopWatch();
        return;
      }
      const fresh = errorElements(scope, false).filter((e) => before.get(e.node) !== e.text);
      if (fresh.length || (!invalidBefore && invalidField(g))) {
        stopWatch();
        send({ type: 'signal', kind: 'error_visible' });
        return;
      }
      if (!isVisible(g.passwordEl) && !visiblePassword(document)) {
        if (challenge()) {
          // The password form gave way to a code or a person's step: not a success yet.
          w.goneSince = null;
          if (!w.challenged) {
            w.challenged = true;
            w.until = Math.max(w.until, now + CHALLENGE_MS);
            send({ type: 'signal', kind: 'challenge' });
          }
          return;
        }
        w.goneSince = w.goneSince || now;
        if (now - w.goneSince >= FORM_GONE_MS) {
          stopWatch();
          send({ type: 'signal', kind: 'form_gone' });
        }
      } else {
        w.goneSince = null;
      }
    }, WATCH_EVERY);
    state.watch = w;
  }

  function submitted(g) {
    if (!g || !g.kind) return;
    const now = Date.now();
    if (state.lastSubmit && state.lastSubmit.container === g.container && now - state.lastSubmit.at < 1000) return;
    state.lastSubmit = { container: g.container, at: now };
    if (g.kind === 'username-first') {
      const username = g.usernameEl ? g.usernameEl.value.trim() : '';
      if (username) send({ type: 'username_step', username: username.slice(0, 1024) });
      return;
    }
    if (g.kind !== 'login' && g.kind !== 'password-step') return;
    // One the page set by script is not the person's: it is not offered. (One the owner's viewer fill put in is the
    // vault's own: the controller refuses its offer.)
    if (!g.passwordEl || !g.passwordEl.value || !state.typed.has(g.passwordEl)) return;
    const username = (g.usernameEl && g.usernameEl.value.trim()) || (g.hiddenUsernameEl && g.hiddenUsernameEl.value.trim()) || '';
    send({ type: 'submitted', username: username.slice(0, 1024), password: g.passwordEl.value, form_signature: signatureOf(g) });
    watchAfterSubmit(g);
  }

  function submitControl(node) {
    const b = node && node.closest ? node.closest('button, input[type=submit], input[type=button], input[type=image], [role=button]') : null;
    if (!b) return null;
    const isSubmit = (b instanceof HTMLButtonElement && b.type === 'submit') || (b instanceof HTMLInputElement && (b.type === 'submit' || b.type === 'image'));
    if (isSubmit && b.form) return null;      // its form's submit event follows
    const words = [b.textContent, b.getAttribute('aria-label'), b.getAttribute('value'), b.getAttribute('title')].filter(Boolean).join(' ');
    return isSubmit || SUBMIT_WORDS.test(words) ? b : null;
  }

  function groupNear(node) {
    if (node.form) return groupOf(formInputs(node.form)[0] || null);
    const input = [...node.getRootNode().querySelectorAll('input')].find((x) => !x.form);
    return input ? groupOf(input) : null;
  }

  // ---------- the worker asks ----------

  function settled() {
    return new Promise((resolve) => {
      const started = Date.now();
      const tick = () => {
        if (document.readyState === 'complete' || Date.now() - started > 3000) setTimeout(resolve, 400);
        else setTimeout(tick, 100);
      };
      tick();
    });
  }

  function pageState() {
    return { login_form: visiblePassword(document), error: errorElements(document.body, true).length > 0,
             challenge: challenge() };
  }

  function closePrompt() {
    if (state.prompt) state.prompt.host.remove();
    state.prompt = null;
  }

  // A login that worked: the owner saves it in the viewer's Password Manager panel, never here (code running as
  // the extension could press a button here). "Not now" drops the offer.
  function showSavePrompt(offer) {
    closePrompt();
    const { host, root } = makeHost();
    const box = el('div', 'box');
    box.setAttribute('role', 'dialog');
    box.setAttribute('aria-label', 'Login waiting to be saved in the OS Password Manager');
    box.appendChild(el('div', 'head', 'OS Password Manager'));
    let site = offer.frame_origin;
    try {
      site = new URL(offer.frame_origin).host;
    } catch (e) {
      // keep the origin text
    }
    box.appendChild(el('div', 'note', 'The login' + (offer.username ? ' for ' + offer.username : '') + ' on ' + site
      + ' worked. To save it, confirm it in the OM Browser viewer\'s Password Manager panel.'));
    const row = el('div', 'row');
    const later = el('button', 'btn', 'Not now');
    later.type = 'button';
    later.addEventListener('click', async (e) => {
      if (!e.isTrusted) return;
      later.disabled = true;
      await send({ type: 'dismiss', offer_id: offer.offer_id });
      closePrompt();
    });
    const close = el('button', 'btn', 'OK');
    close.type = 'button';
    close.addEventListener('click', (e) => {
      if (e.isTrusted) closePrompt();
    });
    row.appendChild(close);
    row.appendChild(later);
    box.appendChild(row);
    root.appendChild(box);
    state.prompt = { host, offer_id: offer.offer_id };
    place(host, -10000, -10000);
    show(host);
    place(host, Math.max(4, window.innerWidth - (box.offsetWidth || 320) - 12), 12);
  }

  chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
    if (sender.id !== chrome.runtime.id || sender.tab || !msg) return false;
    if (msg.type === 'probe') {
      settled().then(() => sendResponse(pageState()));
      return true;
    }
    if (msg.type === 'save_prompt' && window === window.top && msg.offer) {
      showSavePrompt(msg.offer);
      sendResponse({ ok: true });
    } else if (msg.type === 'offer_closed' && state.prompt && state.prompt.offer_id === msg.offer_id) {
      closePrompt();
    }
    return false;
  });

  // ---------- listeners ----------

  document.addEventListener('click', (e) => {
    if (!e.isTrusted) return;
    const control = submitControl(composedTarget(e));
    if (control) submitted(groupNear(control));
  }, true);

  window.addEventListener('keydown', (e) => {
    if (!e.isTrusted) return;
    const t = composedTarget(e);
    if (e.key === 'Enter' && t instanceof HTMLInputElement && !t.form) submitted(groupOf(t));
  }, true);

  document.addEventListener('input', (e) => {
    if (!e.isTrusted) return;
    const t = composedTarget(e);
    if (t instanceof HTMLInputElement) state.typed.add(t);
  }, true);

  document.addEventListener('submit', (e) => {
    const form = e.target;
    if (!(form instanceof HTMLFormElement)) return;
    const first = formInputs(form)[0];
    if (first) submitted(groupOf(first));
  }, true);

  window.addEventListener('pagehide', () => {
    stopWatch();
  });
})();
