'use strict';
// Page observation for verified credential use, and the credential primitives: fill, submit, clear.
//
// Origins and navigation identity come from CDP (Page.getFrameTree: securityOrigin and loaderId
// per frame), never from page JavaScript. Out-of-process iframes are separate `iframe` targets
// whose parentFrameId names their parent frame; they are followed so a frame_id from page.frames
// can be filled whichever process hosts it. Element checks run in an isolated world the engine
// creates per call, so page scripts cannot fake them; field values are never read, only the length
// of the value after a fill is compared (or that it is empty after a clear). Page signals (an error
// shown, a CAPTCHA, a passkey or device prompt, a sign-out control) are booleans and counts computed
// in that world: no page text leaves it.
//
// page.login_fields gives each field the remote address Chromium reported for its frame's document (remote_address,
// from the engine's document responses, null when none was reported): the controller fills a plain http frame only
// when that address is private.
//
// page.typed_password answers, per tab and in every frame, whether a password field holds a non-empty value
// (a yes or no computed in that world: the value never leaves the page). The controller uses it only
// to choose the owner's bounded absence grace. It never empties fields or refuses an agent read.
//
// page.certificate and page.cert_proceed (PES #149 R12 c) read a tab's certificate state from Chromium (the Security
// domain's visible security state: the chain the tab was shown, an interstitial's included, never the page's word) and
// run Chromium's own proceed on a certificate interstitial, once the controller has opened the broker's policy window
// for that host and only while the tab still shows the same host and leaf.
//
// Each call uses its own sessions and detaches them before it returns.

const crypto = require('node:crypto');
const { isIP } = require('node:net');
const { refused, failed, invalid } = require('./rpc');
const redact = require('./redact');

const WORLD = 'om-browser-engine';
const OBJECT_GROUP = 'om-browser-engine';
const INSERT_TIMEOUT_MS = 20 * 60_000; // the controller's credential-flow limit
// tel and number: one-time-code fields; the controller decides which value goes into which field.
const FILL_TYPES = new Set(['text', 'email', 'password', 'tel', 'number']);

// Each function carries a /*ce:...*/ marker so the unit tests' fake browser can answer it.
const FN_COLLECT = `/*ce:collect*/ function () {
  const out = [];
  const walk = root => {
    for (const el of root.querySelectorAll('input, textarea, select, [contenteditable]:not([contenteditable=false])')) out.push(el);
    for (const host of root.querySelectorAll('*')) if (host.shadowRoot) walk(host.shadowRoot);
  };
  walk(document);
  return out;
}`;

// method: how the field's form sends it ('get' puts the values in the URL, where the history keeps them): 'get'
// when the form or any of its submit controls (formmethod) says GET; else the form's method when it names one. A form
// that names none sends by GET too, unless the page's script sends it (a single-page login): 'get' when the form names
// where it goes (an action or formaction other than '' or '#', which are the page's own URL), else 'unset', which
// login_fields keeps only when the page shows a submit handler for it (FINALB-9, VIEWER2-1). null without a form.
// target: where the form's response opens (a submit control's formtarget, the form's target, the document's <base
// target>): '_self', '_blank', or 'other' when one names a window or frame that may already exist (FINALB-8). Names are
// not trimmed: Chromium takes " _blank" as a window's name.
// The submit controls include image buttons, which form.elements leaves out. Read through the prototypes: a form's
// named inputs shadow its own properties (an input named "method"), and a named form the document's (a form named
// "querySelector" or "forms").
const FN_DESCRIBE = `/*ce:describe*/ function () {
  const read = (proto, name, el) => Object.getOwnPropertyDescriptor(proto, name).get.call(el);
  const forms = Array.from(read(Document.prototype, 'forms', document));
  const has = (el, name) => Element.prototype.hasAttribute.call(el, name);
  const attr = (el, name) => Element.prototype.getAttribute.call(el, name);
  const all = selector => Array.from(Document.prototype.querySelectorAll.call(document, selector));
  const controls = form => Array.from(read(HTMLFormElement.prototype, 'elements', form))
    .filter(c => c instanceof HTMLButtonElement || c instanceof HTMLInputElement)
    .concat(all('input[type=image]').filter(c => c.form === form));
  const elsewhere = value => !/^\\s*#?\\s*$/.test(value || '');
  const method = form => {
    if (!form) return null;
    const said = (has(form, 'method') ? [read(HTMLFormElement.prototype, 'method', form)] : [])
      .concat(controls(form).filter(c => has(c, 'formmethod')).map(c => c.formMethod));
    if (said.includes('get')) return 'get';
    if (has(form, 'method')) return read(HTMLFormElement.prototype, 'method', form);
    const action = (has(form, 'action') && elsewhere(attr(form, 'action')))
      || controls(form).some(c => has(c, 'formaction') && elsewhere(attr(c, 'formaction')));
    return action ? 'get' : 'unset';
  };
  const target = form => {
    if (!form) return null;
    const base = all('base[target]')[0];
    const named = [has(form, 'target') ? read(HTMLFormElement.prototype, 'target', form) : (base ? base.target : '')]
      .concat(controls(form).filter(c => has(c, 'formtarget')).map(c => c.formTarget));
    const kinds = named.map(t => { const v = String(t).toLowerCase(); return v === '' || v === '_self' ? '_self' : v === '_blank' ? '_blank' : 'other'; });
    return kinds.includes('other') ? 'other' : kinds.includes('_blank') ? '_blank' : '_self';
  };
  const localAction = form => !form || [read(HTMLFormElement.prototype, 'action', form),
    ...controls(form).filter(c => has(c, 'formaction')).map(c => c.formAction)].every(action => {
    try { return new URL(action, document.baseURI).origin === location.origin; } catch { return false; }
  });
  // The dialog that holds a field: the nearest one up the page as it is drawn, through slots and shadow roots, which
  // closest() does not cross (#1312). By node type, never instanceof: an element that the page moved here out of a
  // frame can still belong to the frame's realm.
  const DIALOGS = 'dialog, [role=dialog], [role=alertdialog], [aria-modal=true]';
  const isDialog = n => Element.prototype.matches.call(n, DIALOGS);
  const up = n => {
    const slot = read(Element.prototype, 'assignedSlot', n);
    if (slot) return slot;
    const parent = read(Node.prototype, 'parentNode', n);
    const type = parent && read(Node.prototype, 'nodeType', parent);
    return type === 1 ? parent : type === 11 ? parent.host || null : null;   // an element, or a shadow root
  };
  const path = el => { const out = []; for (let n = el; n; n = up(n)) out.push(n); return out; };
  const dialogs = [];         // the dialogs that hold a field, numbered in the order of their first one
  return this.map(el => {
    const style = getComputedStyle(el);
    const rect = el.getBoundingClientRect();
    const type = el.tagName === 'INPUT' ? (attr(el, 'type') || 'text').toLowerCase() : 'other';
    const visible = el.isConnected && rect.width > 0 && rect.height > 0 && style.visibility !== 'hidden'
      && style.display !== 'none' && (typeof el.checkVisibility !== 'function' || el.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true }));
    // Some code widgets draw their digit boxes over a transparent input. Report this separately from visibility.
    let transparentOtp = false;
    if (!visible && style.opacity === '0' && style.visibility === 'visible' && style.display !== 'none'
        && el.isConnected && ['text', 'tel', 'number'].includes(type)
        && typeof el.checkVisibility === 'function' && el.checkVisibility({ checkOpacity: false, checkVisibilityCSS: true })
        && Math.min(rect.right, window.innerWidth) - Math.max(rect.left, 0) >= 4
        && Math.min(rect.bottom, window.innerHeight) - Math.max(rect.top, 0) >= 4) {
      const ac = (attr(el, 'autocomplete') || '').toLowerCase().trim();
      const name = (attr(el, 'name') || '').toLowerCase().replace(/[-_]/g, '');
      transparentOtp = ac.split(/\\s+/).at(-1) === 'one-time-code' && !/\\b(?:new|current)-password\\b/.test(ac)
        || ['', 'off', 'on'].includes(ac) && /^(?:otp|totp|2fa|mfa|onetime)(?:code)?$/.test(name)
          && (attr(el, 'inputmode') || '').toLowerCase() === 'numeric';
    }
    // The dialog that holds the field and its number (#1312), and whether it asks for a sign-in code in its one text
    // field or in boxes of one character. Only these answers leave the page, never its text.
    const dialog = visible && path(el).find(isDialog) || null;
    if (dialog && !dialogs.includes(dialog)) dialogs.push(dialog);
    const entries = dialog ? Array.from(Element.prototype.querySelectorAll.call(dialog, 'input')).filter(i => i.getClientRects().length > 0
      && !['hidden', 'button', 'submit', 'reset', 'image', 'checkbox', 'radio'].includes((attr(i, 'type') || 'text').toLowerCase())) : [];
    const dialogCode = entries.length > 0 && (entries.length === 1 || entries.every(i => i.maxLength === 1))
      && /\\b(?:authenticator|two[- ](?:factor|step)|2fa|one[- ]time (?:pass)?code|(?:verification|authentication) code|authentication app|(?:\\d+|six)[- ]digit code)\\b/i.test(dialog.innerText || '');
    return { type, visible, transparentOtp, dialog: !!dialog, dialogIndex: dialogs.indexOf(dialog), dialogCode, disabled: el.disabled, readOnly: el.readOnly,
      form: el.form ? forms.indexOf(el.form) : -1, maxLength: typeof el.maxLength === 'number' ? el.maxLength : -1,
      method: method(el.form), target: target(el.form), localAction: localAction(el.form) };
  });
}`;

// A password field is one of type password, or a text field that says it holds one: a password shown with the
// page's "show password" button keeps its autocomplete, its name or id, or the masking style it had. `surely` is the
// narrower kind (type password, a password autocomplete, or masking): a name or id alone (passport, passenger) may be
// no password. `filled(root, test)` lists the frame's fields of that kind that hold a value (open shadow roots
// included); the values are never read out.
const SECRET_FIELDS = `
  const surely = el => {
    if (el.type === 'password') return true;
    if (!['text', 'search', 'tel', 'email', 'url'].includes(el.type)) return false;
    if (/\\b(current|new)-password\\b/i.test(el.getAttribute('autocomplete') || '')) return true;
    const mask = getComputedStyle(el).getPropertyValue('-webkit-text-security');
    return !!mask && mask !== 'none';
  };
  const secret = el => surely(el) || (['text', 'search', 'tel', 'email', 'url'].includes(el.type)
    && /pass|pwd|secret|(^|[^a-z])pw([^a-z]|$)/i.test((el.getAttribute('name') || '') + ' ' + (el.id || '')));
  const filled = (root, test = secret, out = []) => {
    for (const el of root.querySelectorAll('input')) if (el.value !== '' && test(el)) out.push(el);
    for (const host of root.querySelectorAll('*')) if (host.shadowRoot) filled(host.shadowRoot, test, out);
    return out;
  };`;

// Whether any password field of the frame holds a value: a boolean, never the value.
const FN_TYPED = `/*ce:typed*/ function () {${SECRET_FIELDS}
  return filled(document).length > 0;
}`;

// What the frame shows around a login: a visible error indicator, a
// CAPTCHA, a passkey or security-key prompt, a device-approval prompt, a sign-out control. Nothing
// but a bounded visible device prompt can leave as text; input values are never read.
const FN_SIGNALS = `/*ce:signals*/ function (field) {
  const shown = el => {
    if (!el || !el.isConnected) return false;
    const style = getComputedStyle(el);
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0 && style.visibility !== 'hidden' && style.display !== 'none'
      && (typeof el.checkVisibility !== 'function' || el.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true }));
  };
  const said = el => ((el.textContent || '').trim().length > 0);
  const errors = new Set();
  const errorMarkers = '[role=alert], .error, .errors, .alert-danger, .alert-error, .invalid-feedback, .form-error, .field-error, [data-error], [id*=error i], [class*=error i]';
  // Assertive says when to announce, not that a login failed: Google announces "Welcome" at its password step.
  // Explicit markers keep their meaning in every language; bare announcements need failure wording (English/Spanish).
  const failureText = /\\b(error(?:s|es)?|wrong|incorrect(?:[oa]s?)?|inv[aá]lid(?:[oa]s?)?|no (?:es )?v[aá]lid[oa]s?|fail(?:ed|ures?)|unsuccessful|fallid[oa]s?|fall[oó]s?|access denied|try again|int[eé]ntalo de nuevo)\\b/i;
  const rejection = text => failureText.test(text.normalize('NFD').replace(/[\\u0300-\\u036f]/g, '')
    .replace(/\\b(?:no hay|no|sin|0)\\s+(?:error(?:s|es)?|failures?|fallos?)\\b/gi, '')
    .replace(/\\b(?:error(?:s|es)?|failures?|fallos?)\\s*:\\s*0(?!\\w|[.,][0-9])/gi, ''));
  for (const el of document.querySelectorAll(errorMarkers + ', [aria-live=assertive]'))
    if (shown(el) && said(el) && !el.querySelector('input, form')
        && (el.matches(errorMarkers) || rejection(el.textContent || ''))) errors.add(el);
  for (const el of document.querySelectorAll('input[aria-invalid=true], [aria-invalid=true] input'))
    if (shown(el)) errors.add(el);
  const text = ((document.body && document.body.innerText) || '').slice(0, 50000);
  const frames = Array.from(document.querySelectorAll('iframe')).filter(shown).map(f => f.src || '');
  const captcha = frames.some(src => /recaptcha\\/api2\\/(anchor|bframe)|hcaptcha|challenges\\.cloudflare\\.com|arkoselabs|funcaptcha|captcha/i.test(src)
      && !/size=invisible|checkbox-invisible/i.test(src))
    || /\\b(captcha|i'?m not a robot|verify (that )?you('| a)re (a )?human)\\b/i.test(text);
  const passkey = /\\b(passkey|security key|use your (security )?key|touch your (security )?key|insert your (security )?key|webauthn|windows hello|face id|touch id)\\b/i.test(text);
  const deviceHint = /\\b(check your (phone|device)|approve (this |the )?(sign[- ]?in|login|request)|tap (yes|approve)|match the number|we sent a (notification|prompt)|open the [a-z ]{1,30} app to (approve|confirm)|confirm (it'?s|that it'?s) you on)\\b/i;
  const device = deviceHint.test(text);
  const out = Array.from(document.querySelectorAll('a, button, [role=button], [role=menuitem]'))
    .some(el => shown(el) && /^\\s*(sign|log) ?(out|off)\\s*$/i.test(el.textContent || el.getAttribute('aria-label') || ''));
  const result = { error_count: errors.size, captcha, passkey, device_approval: device, signed_in: out, ready: document.readyState === 'complete' };
  const otp = /\\b(?:enter|type)\\s+(?:the\\s+|your\\s+)?(?:(?:one[- ]time|2fa|two[- ]factor)\\s+code|(?:\\d+-digit\\s+)?code\\s+from\\s+(?:your\\s+|the\\s+)?authenticator(?:\\s+app)?)\\b/i;
  const instruction = el => shown(el) && otp.test(Array.from(el.childNodes)
    .filter(n => n.nodeType === 3).map(n => n.textContent).join(' '));
  const descriptions = (field?.getAttribute('aria-describedby') || '').trim().split(/\\s+/).filter(Boolean);
  if (Array.from(field?.labels || []).some(instruction)
      || descriptions.some(id => instruction(field.getRootNode().getElementById(id)))) result.otp_prompt = true;
  let branch = field;
  // A heading can sit just outside a form in its section. Ambient text belongs to
  // this step only inside its form or a group without a different form.
  for (let level = 0; !result.otp_prompt && branch?.parentElement && level < 4; level++, branch = branch.parentElement) {
    const area = branch.parentElement;
    if (area === document.body) break;
    if (area.matches('main, [role=main], aside, header, footer, nav')) break;
    const localGroup = (branch === field || branch === field.form)
      && area.matches('fieldset, section, dialog, [role=dialog], [role=group]')
      && !Array.from(area.querySelectorAll('form')).some(form => form !== field.form);
    if (area !== field.form && !localGroup) continue;
    if (instruction(area) || Array.from(area.childNodes).some(el => el.nodeType === 1
        && el.matches('p, legend, h1, h2, h3, div, span') && instruction(el))) {
      result.otp_prompt = true;
      break;
    }
  }
  if (device) {
    // Use rendered text, excluding controls (including textarea defaults), hidden subtrees and
    // embedded documents. Keep complete text or omit it; a clipped quote is not a readable prompt.
    const ignored = el => /^(INPUT|TEXTAREA|SELECT|OPTION|SCRIPT|STYLE|NOSCRIPT|TEMPLATE|IFRAME)$/.test(el.tagName);
    const read = el => {
      if (!shown(el) || ignored(el)) return '';
      if (!Array.from(el.querySelectorAll('*')).some(n => ignored(n) || !shown(n))) return el.innerText || '';
      const children = Array.from(el.childNodes).map(n => n.nodeType === 3 ? n.textContent : n.nodeType === 1 ? read(n) : '');
      if (children.includes(null)) return null;
      const parts = children.filter(t => t.trim());
      const rendered = el.innerText || '';
      let start = -1, end = 0;
      for (const part of parts) {
        const at = rendered.indexOf(part, end);
        // Preserve the page's whitespace, and omit an unreadable quote rather than invent a gap.
        if (at < 0 || start >= 0 && /\\S/.test(rendered.slice(end, at))) return null;
        if (start < 0) start = at;
        end = at + part.length;
      }
      return start < 0 ? '' : rendered.slice(start, end);
    };
    const root = Array.from(document.querySelectorAll('main, [role=main]')).find(shown) || document.body;
    const prompt = (read(root) || '').trim();
    if (prompt && prompt.length <= 1600 && deviceHint.test(prompt)) {
      const lines = prompt.split(/\\n/).map(s => s.trim()).filter(Boolean);
      const numbers = new Set();
      let ambiguous = false;
      for (const m of prompt.matchAll(/\\b(?:tap|match|choose|select)\\s+(?:the\\s+)?(?:number\\s+)?([0-9]+)\\b(?![.,][0-9])(?=([^\\n.!?]*))/gi)) {
        // A list of choices is not an instruction identifying one of them.
        if (/\\b(?:or|and)\\s+(?:the\\s+)?(?:number\\s+)?[0-9]/i.test(m[2]) || !/^\\s*(?:$|on\\b|to\\b|in\\b)/i.test(m[2])) ambiguous = true;
        else numbers.add(m[1]);
      }
      if (/\\b(?:match|tap|choose|select)\\s+(?:the\\s+)?number\\b/i.test(prompt)) {
        for (let i = 0; i < lines.length; i++) {
          if (!/^[0-9]+$/.test(lines[i])) continue;
          if (/(?:expir(?:e[sd]?|y)|remaining|time left)(?:\\s+in)?\\s*$/i.test(lines[i - 1] || '')
              || /^(?:seconds?|minutes?|segundos?|minutos?|remaining)\\b/i.test(lines[i + 1] || '')) continue;
          numbers.add(lines[i]);
        }
      }
      const named = /^Check your ([^\\n.!?]+)[.!?]?$/im.exec(prompt);
      const name = named && named[1].trim();
      const expires = lines.filter(s => /\\b(expir(?:e[sd]?|y|ation)|time left|remaining)\\b/i.test(s));
      const number = Array.from(numbers)[0];
      result.device_challenge = {
        prompt, number: !ambiguous && numbers.size === 1 && /^[0-9]{1,3}$/.test(number) ? number : null,
        device: name && name.length <= 160 && !/^(phone|device)$/i.test(name) ? name : null,
        expiry: expires.length === 1 && expires[0].length <= 160 ? expires[0] : null,
      };
    }
  }
  return result;
}`;

// Focus, and whether the tab is the one shown: Chromium does not deliver key events to a document
// that loaded while its tab was in the background, so a hidden tab is submitted by its control.
// The field's form and its ancestor elements, and the shadow root that holds it, if one does: where a page's own
// handler for that form's submit sits. Not a shadow host or anything above it (submit is not composed: it never leaves
// the shadow tree). Not the document or the window either: a listener there is as likely a tag that watches every form
// (analytics) as the login's handler, so a login sent only by a handler there (jQuery's delegated events, React 16) is
// refused get_form rather than filled on that evidence; CE's guard stops a GET such a page does not cancel all the same.
const FN_ANCESTORS = `/*ce:ancestors*/ function () {
  const out = [];
  for (let n = this.form; n; n = n.parentElement) out.push(n);
  const root = this.form && Node.prototype.getRootNode.call(this.form);
  if (root instanceof ShadowRoot) out.push(root);
  return out;
}`;

// CE's guard on the field's form, in CE's own world, set before a value goes in (VIEWER2-1): a native GET submission
// would put the fields in the address, where the history keeps them. Its submit event is seen first and last where it
// ends (the window, or the shadow root that holds the form: submit is not composed). After the page's own handlers, a
// GET submission (its submitter's method) nobody cancelled is cancelled. One that goes on all the same, because a page
// handler stopped the event before it got there, loses its password entries (the fields that are surely password
// fields, a password shown as text included) as its entry list is built (formdata). A page's own new FormData(form)
// fires formdata too, during its handler or later, and keeps them: only the formdata that follows a submit event
// dispatched to its end, uncancelled, with a GET submitter is the submission's. A page's own form.submit() fires no
// submit event and is not guarded (docs/browser/BROWSER.md, Limits). Either marks the form (data-om-get-stopped), never with a
// value, so page.submit can say so; each new guard clears the mark.
const FN_GUARD = `/*ce:guard*/ function () {${SECRET_FIELDS}
  const form = this.form;
  if (!form) return false;
  const read = (proto, name, el) => Object.getOwnPropertyDescriptor(proto, name).get.call(el);
  const method = submitter => submitter && Element.prototype.hasAttribute.call(submitter, 'formmethod')
    ? submitter.formMethod : read(HTMLFormElement.prototype, 'method', form);
  const mark = () => Element.prototype.setAttribute.call(form, 'data-om-get-stopped', '');
  Element.prototype.removeAttribute.call(form, 'data-om-get-stopped');
  const root = Node.prototype.getRootNode.call(form);
  const end = root instanceof ShadowRoot ? root : window;
  let last = null;
  end.addEventListener('submit', e => { if (e.target === form) last = e; }, true);
  end.addEventListener('submit', e => {
    if (e.target === form && !e.defaultPrevented && method(e.submitter) === 'get') { e.preventDefault(); mark(); }
  });
  form.addEventListener('formdata', e => {
    if (!last || last.eventPhase !== Event.NONE) return;
    const submission = !last.defaultPrevented && method(last.submitter) === 'get';
    last = null;
    if (!submission) return;
    for (const el of Array.from(read(HTMLFormElement.prototype, 'elements', form)))
      if (el instanceof HTMLInputElement && el.name && surely(el)) e.formData.delete(el.name);
    mark();
  });
  return true;
}`;

// Whether CE's guard stopped (or emptied) a GET submission of the field's form.
const FN_STOPPED = `/*ce:stopped*/ function () {
  return !!this.form && Element.prototype.hasAttribute.call(this.form, 'data-om-get-stopped');
}`;

const FN_FOCUSED = `/*ce:focused*/ function () {
  if (document.activeElement !== this) this.focus();
  return { focused: document.activeElement === this, visible: document.visibilityState === 'visible' };
}`;

// The form's own submit control: the first enabled, visible submit button of the field's form.
const FN_ACTIVATE = `/*ce:activate*/ function () {
  const form = this.form;
  if (!form) return { done: false, why: 'no_form' };
  const isSubmit = c => (c.tagName === 'BUTTON' && (c.getAttribute('type') || 'submit').toLowerCase() === 'submit')
    || (c.tagName === 'INPUT' && ['submit', 'image'].includes((c.getAttribute('type') || '').toLowerCase()));
  const shown = el => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el); return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const control = Array.from(form.elements).find(c => isSubmit(c) && !c.disabled && shown(c));
  if (!control) return { done: false, why: 'no_submit_control' };
  control.click();
  return { done: true };
}`;

// Empties the field the engine filled, as the page's own input events would see it.
const FN_CLEAR = `/*ce:clear*/ function () {
  if (!this.isConnected || this.ownerDocument !== document) return { empty: false };
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
  setter.call(this, '');
  this.dispatchEvent(new Event('input', { bubbles: true }));
  this.dispatchEvent(new Event('change', { bubbles: true }));
  return { empty: this.value.length === 0 };
}`;

const FN_STATE = `/*ce:state*/ function () {
  const el = this;
  const style = el.isConnected ? getComputedStyle(el) : null;
  const rect = el.getBoundingClientRect();
  const visible = !!style && rect.width > 0 && rect.height > 0 && style.visibility !== 'hidden' && style.display !== 'none'
    && (typeof el.checkVisibility !== 'function' || el.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true }));
  return { connected: el.isConnected, sameDocument: el.ownerDocument === document, tag: el.tagName,
    type: el.tagName === 'INPUT' ? (el.getAttribute('type') || 'text').toLowerCase() : null,
    disabled: !!el.disabled, readOnly: !!el.readOnly, visible };
}`;

const FN_SELECT = `/*ce:select*/ function () {
  if (document.activeElement !== this) this.focus();
  if (typeof this.select === 'function') this.select();
  return { focused: document.activeElement === this };
}`;

const FN_VERIFY = `/*ce:verify*/ function (expectedLength) {
  return { focused: document.activeElement === this, lengthMatches: this.value.length === expectedLength };
}`;

const KEPT_ATTRIBUTES = ['type', 'name', 'id', 'autocomplete', 'placeholder', 'aria-label', 'inputmode', 'maxlength'];
const USERNAME_HINT = /user|e-?mail|login|account|ident|phone/i;
// A one-time code: autocomplete one-time-code, otp/code/totp/2fa-like names, or a short numeric field.
const CODE_WORDS = new Set(['otp', 'totp', 'hotp', '2fa', 'mfa', 'tfa', 'code', 'passcode', 'pin', 'verification', 'verify', 'onetime']);
const NOT_CODE = /zip|postal|post[-_ ]?code|promo|coupon|voucher|discount|gift|country|area|referral|invite|captcha/i;

// Whether an attribute names a one-time code: its words (camelCase, snake_case, kebab-case or spaced)
// include otp, code, 2fa and the like, and it is not a postal, promo or similar code.
function codeHint(text) {
  if (typeof text !== 'string' || !text || NOT_CODE.test(text)) return false;
  const words = text.replace(/([a-z0-9])([A-Z])/g, '$1 $2').toLowerCase().replace(/one[-_ ]?time/g, 'onetime').replace(/two[-_ ]?factor/g, '2fa').split(/[^a-z0-9]+/);
  return words.some(w => CODE_WORDS.has(w));
}
const CODE_TYPES = new Set(['text', 'tel', 'number', 'password']);
const NON_FIELDS = new Set(['hidden', 'button', 'submit', 'reset', 'image', 'checkbox', 'radio']);
const SEARCH_FIELD = /search|query|^q$/i;
const OTP_PROMPT_REASON = 'visible one-time-code prompt';
const SIGNALS_NONE = { error_count: 0, captcha: false, passkey: false, device_approval: false, signed_in: false, ready: true };

function normalizeOrigin(value) {
  if (typeof value !== 'string' || !value) return null;
  let u;
  try { u = new URL(value); } catch { return null; }
  if (u.origin === 'null' || !/^https?:$/.test(u.protocol)) return null;
  if (/\s/.test(value) || u.pathname !== '/' || u.search || u.hash || u.username || u.password) return null;
  return u.origin;
}

// ---- certificates (PES #149 R12 c) ----

// The net errors Chromium shows a certificate interstitial for (net::IsCertificateError).
const CERT_ERROR = /^net::ERR_(?:CERT_[A-Z0-9_]+|SSL_PINNED_KEY_NOT_IN_CERT_CHAIN)$/;
const NET_ERROR = /^net::ERR_[A-Z0-9_]{1,64}$/;
// What a certificate interstitial says of itself: whether Chromium lets it proceed (its loadTimeData `overridable`,
// false while SSLErrorOverrideAllowed is false and no window names the host) and whether its controller is there.
const FN_INTERSTITIAL = `/*ce:interstitial*/ (() => {
  try {
    const overridable = typeof loadTimeData === 'object' && loadTimeData.valueExists('overridable')
      && loadTimeData.getBoolean('overridable') === true;
    const controller = typeof certificateErrorPageController === 'object'
      && typeof certificateErrorPageController.proceed === 'function';
    return { overridable, controller };
  } catch (e) {
    return { overridable: false, controller: false };
  }
})()`;
// Chromium's own proceed on its certificate interstitial: the decision it then keeps names the host, the error and
// the chain the interstitial was shown for.
const FN_PROCEED = '/*ce:proceed*/ certificateErrorPageController.proceed()';

// The SHA-256 of a certificate's DER, given as CDP gives it (base64), or null.
function leafSha256(der64) {
  if (typeof der64 !== 'string' || !der64 || der64.length > 1024 * 1024 || !/^[A-Za-z0-9+/]+={0,2}$/.test(der64)) return null;
  const der = Buffer.from(der64, 'base64');
  return der.length ? crypto.createHash('sha256').update(der).digest('hex') : null;
}

// The host of an https URL as the ledger names it: lowercase, IPv6 without brackets, no port; null for anything else.
function httpsHost(url) {
  let u;
  try { u = new URL(url); } catch { return null; }
  if (u.protocol !== 'https:' || !u.hostname) return null;
  return u.hostname.replace(/^\[(.*)\]$/, '$1').toLowerCase();
}

// A tab's visible security state (Security.visibleSecurityStateChanged, sent once Security.enable runs): the error
// Chromium reports for the main frame's certificate, and the leaf's SHA-256 and the chain's length.
async function visibleSecurity(session, timeoutMs = 2000) {
  let resolve;
  const got = new Promise(r => { resolve = r; });
  session.on('Security.visibleSecurityStateChanged', q => resolve(q && q.visibleSecurityState));
  let timer;
  const late = new Promise(r => { timer = setTimeout(() => r(null), timeoutMs); });
  try {
    await session.send('Security.enable');
    const state = await Promise.race([got, late]);
    const c = state && state.certificateSecurityState;
    const chain = c && Array.isArray(c.certificate) ? c.certificate : [];
    const error = c && typeof c.certificateNetworkError === 'string' && NET_ERROR.test(c.certificateNetworkError)
      ? c.certificateNetworkError : null;
    const leaf = leafSha256(chain[0]);
    const certError = error && CERT_ERROR.test(error) ? true : state && state.securityState === 'secure' && leaf && !error ? false : null;
    return { error, leaf, chain: chain.length, certError, observed: !!state };
  } finally {
    clearTimeout(timer);
    await session.send('Security.disable').catch(() => {});
  }
}

function flattenTree(node, parentId, hostTargetId, out) {
  const f = node.frame;
  out.push({ frame_id: f.id, parent_frame_id: parentId || f.parentId || null, url: f.url + (f.urlFragment || ''),
    security_origin: f.securityOrigin, loader_id: f.loaderId, name: f.name || null, host_target_id: hostTargetId });
  for (const c of node.childFrames || []) flattenTree(c, f.id, hostTargetId, out);
  return out;
}

// R12's host syntax, for the mechanism's fail-closed unknown-state check. The controller and broker also require the
// connected/resolved private address; this predicate alone never authorizes a certificate or fill.
function privateHost(host) {
  if (typeof host !== 'string') return false;
  if (isIP(host) === 4) {
    const [a, b] = host.split('.').map(Number);
    return a === 10 || a === 172 && b >= 16 && b <= 31 || a === 192 && b === 168 || a === 169 && b === 254;
  }
  if (isIP(host) === 6) {
    const mapped = /^::ffff:([0-9a-f]{1,4}):([0-9a-f]{1,4})$/i.exec(host);
    if (mapped) {
      const high = parseInt(mapped[1], 16), low = parseInt(mapped[2], 16);
      return privateHost([high >>> 8, high & 255, low >>> 8, low & 255].join('.'));
    }
    return /^fd[0-9a-f]{2}:|^fe[89ab][0-9a-f]:/i.test(host);
  }
  return /\.(?:local|lan|home\.arpa)$/.test(host);
}

class Pages {
  constructor({ control, isTarget, captureActive, onFilled, addressOf, certificateOf, diag }) {
    this.control = control;           // the engine's browser-level control session
    this.isTarget = isTarget;         // async (targetId) -> targetInfo | null
    this.captureActive = captureActive;
    this.onFilled = onFilled;         // (targetId, release): keeps redacting while the page may hold the value
    this.fieldWrites = new Map();    // pending fill or clear, keyed to the original field and document
    this.addressOf = addressOf || (() => null);   // (frameId, loaderId) -> remote address of that document, or null
    this.certificateOf = certificateOf || (() => ({ certificate_error: null, certificate_state: 'unknown', leaf_sha256: null }));
    this.diag = diag;
  }

  async _pageTarget(targetId) {
    if (typeof targetId !== 'string' || !targetId) throw invalid('target_id must be a string');
    const info = await this.isTarget(targetId);
    if (!info) return null;
    if (info.type !== 'page') throw refused('not_a_page');
    return info;
  }

  // All frames of a page target, following out-of-process iframes. Returns the sessions it opened
  // so a caller can keep using them; the caller detaches them.
  async _frames(targetId) {
    const sessions = new Map();
    const frames = [];
    const page = await this.control.attachChild(targetId, 'page-observe');
    sessions.set(targetId, page);
    const { frameTree } = await page.send('Page.getFrameTree');
    flattenTree(frameTree, null, targetId, frames);
    const known = new Set(frames.map(f => f.frame_id));
    const { targetInfos } = await this.control.send('Target.getTargets');
    const iframes = targetInfos.filter(t => t.type === 'iframe' && t.parentFrameId);
    const missed = new Set();
    let added = true;
    while (added) {
      added = false;
      for (const t of iframes) {
        if (sessions.has(t.targetId) || missed.has(t.targetId) || !known.has(t.parentFrameId)) continue;
        let s;
        try { s = await this.control.attachChild(t.targetId, 'oopif-observe'); } catch { missed.add(t.targetId); continue; }
        sessions.set(t.targetId, s);
        const tree = (await s.send('Page.getFrameTree')).frameTree;
        const sub = flattenTree(tree, t.parentFrameId, t.targetId, []);
        for (const f of sub) { frames.push(f); known.add(f.frame_id); }
        added = true;
      }
    }
    return { frames, sessions, missed: missed.size };
  }

  async _release(sessions) {
    for (const s of [...sessions.values()].reverse()) await s.detach();
  }

  async frames({ target_id: targetId }) {
    if (!await this._pageTarget(targetId)) throw refused('target_gone');
    const { frames, sessions } = await this._frames(targetId);
    await this._release(sessions);
    return { target_id: targetId, frames };
  }

  async observe({ target_id: targetId }) {
    const info = await this._pageTarget(targetId);
    if (!info) throw refused('target_gone');
    const s = await this.control.attachChild(targetId, 'page-observe');
    try {
      const { frameTree } = await s.send('Page.getFrameTree');
      const f = frameTree.frame;
      return { target_id: targetId, frame_id: f.id, url: f.url + (f.urlFragment || ''), origin: f.securityOrigin,
        loader_id: f.loaderId, title: info.title };
    } finally {
      await s.detach();
    }
  }

  async _world(session, frameId) {
    const { executionContextId } = await session.send('Page.createIsolatedWorld', { frameId, worldName: WORLD, grantUniveralAccess: false });
    return executionContextId;
  }

  // Whether the page shows a handler for the field's form's submit: a submit listener of the page's own script on the
  // form or one of its ancestor elements. DOMDebugger reports the listeners of the world the object was resolved in,
  // so each element is resolved in the page's main world. Without one, a form that names no method is sent by GET.
  async _handlesSubmit(s, objectId) {
    const list = await s.send('Runtime.callFunctionOn', { functionDeclaration: FN_ANCESTORS, objectId, objectGroup: OBJECT_GROUP, returnByValue: false });
    if (!list.result || !list.result.objectId) return false;
    const props = await s.send('Runtime.getProperties', { objectId: list.result.objectId, ownProperties: true });
    for (const p of props.result.filter(p => /^\d+$/.test(p.name) && p.value && p.value.objectId)) {
      const { node } = await s.send('DOM.describeNode', { objectId: p.value.objectId });
      const { object } = await s.send('DOM.resolveNode', { backendNodeId: node.backendNodeId, objectGroup: OBJECT_GROUP });
      const { listeners } = await s.send('DOMDebugger.getEventListeners', { objectId: object.objectId, depth: 0 });
      if ((listeners || []).some(l => l.type === 'submit')) return true;
    }
    return false;
  }

  async login_fields({ target_id: targetId }) {
    if (!await this._pageTarget(targetId)) throw refused('target_gone');
    const { frames, sessions } = await this._frames(targetId);
    const fields = [];
    const signals = { ...SIGNALS_NONE };
    const frameSignals = [];
    let visibleFields = 0;
    let inputCount = 0;
    let transparentField = null;
    let complete = true;
    let mainObserved = false;
    let passwordPresent = false;
    try {
      for (const frame of frames) {
        const s = sessions.get(frame.host_target_id);
        let contextId;
        try { contextId = await this._world(s, frame.frame_id); } catch { complete = false; continue; }
        const list = await s.send('Runtime.callFunctionOn', { functionDeclaration: FN_COLLECT, executionContextId: contextId, objectGroup: OBJECT_GROUP, returnByValue: false });
        if (list.exceptionDetails || !list.result || !list.result.objectId) { complete = false; continue; }
        const described = await s.send('Runtime.callFunctionOn', { functionDeclaration: FN_DESCRIBE, objectId: list.result.objectId, returnByValue: true });
        const states = described.result?.value;
        if (described.exceptionDetails || !Array.isArray(states)) { complete = false; continue; }
        const props = await s.send('Runtime.getProperties', { objectId: list.result.objectId, ownProperties: true });
        const elements = props.result.filter(p => /^\d+$/.test(p.name) && p.value && p.value.objectId)
          .sort((a, b) => Number(a.name) - Number(b.name));
        const candidates = [];
        const handled = new Map();       // form -> whether the page handles its submit
        for (const el of elements) {
          const state = states[Number(el.name)];
          if (!state) { complete = false; continue; }
          if (state.method === 'unset') {
            // A form outside the document's forms (in a shadow root) has no index: each field's is asked on its own.
            const form = state.form >= 0 ? state.form : 'field ' + el.name;
            if (!handled.has(form)) handled.set(form, await this._handlesSubmit(s, el.value.objectId).catch(() => false));
            if (!handled.get(form)) state.method = 'get';
          }
          const { node } = await s.send('DOM.describeNode', { objectId: el.value.objectId });
          const attrs = {};
          const raw = node.attributes || [];
          for (let i = 0; i + 1 < raw.length; i += 2) if (KEPT_ATTRIBUTES.includes(raw[i].toLowerCase())) attrs[raw[i].toLowerCase()] = raw[i + 1].slice(0, 200);
          candidates.push({ backend_node_id: node.backendNodeId, attributes: attrs, state, objectId: el.value.objectId,
            isInput: node.nodeName === 'INPUT' });
        }
        const inputs = candidates.filter(c => c.isInput);
        inputCount += inputs.length;
        const transparent = !frame.parent_frame_id && inputs.length === 1 && inputs[0].state.transparentOtp === true
          ? inputs[0] : null;
        const editable = candidates.filter(c => (c.state.visible || c === transparent) && !NON_FIELDS.has(c.state.type));
        visibleFields += editable.length;
        passwordPresent ||= candidates.some(c => c.state.type === 'password');
        const otpField = !frame.parent_frame_id && editable.length === 1 && CODE_TYPES.has(editable[0].state.type)
          ? [{ objectId: editable[0].objectId }] : [];
        const sig = await s.send('Runtime.callFunctionOn', { functionDeclaration: FN_SIGNALS, executionContextId: contextId,
          arguments: otpField, returnByValue: true }).catch(() => null);
        const v = sig && sig.result && sig.result.value;
        for (let i = 0; i < candidates.length; i++) {
          const c = candidates[i];
          const type = c.state.type;
          let kind = null;
          const reasons = [];
          const ac = (c.attributes.autocomplete || '').toLowerCase();
          const codeAttr = ['name', 'id', 'placeholder', 'aria-label'].find(k => codeHint(c.attributes[k]));
          // A short numeric field is a code unless it says it is a username (a phone number, say).
          const shortNumeric = (c.attributes.inputmode || '').toLowerCase() === 'numeric' && c.state.maxLength >= 1 && c.state.maxLength <= 10
            && !['name', 'id', 'placeholder', 'aria-label'].some(k => USERNAME_HINT.test(c.attributes[k] || '')) && !/\b(username|email|tel)\b/.test(ac);
          if (CODE_TYPES.has(type) && /\bone-time-code\b/.test(ac)) { kind = 'code'; reasons.push('autocomplete=one-time-code'); }
          else if (c === transparent) { kind = 'code'; reasons.push('named numeric OTP field'); }
          else if (CODE_TYPES.has(type) && type !== 'password' && (codeAttr || shortNumeric)) {
            kind = 'code';
            if (codeAttr) reasons.push(`${codeAttr} looks like a one-time code`);
            if (shortNumeric) reasons.push(`inputmode=numeric, maxlength=${c.state.maxLength}`);
          } else if (type === 'password') { kind = 'password'; reasons.push('type=password'); } else if (type === 'email' || type === 'text' || type === 'tel') {
            if (type === 'email') reasons.push('type=email');
            if (/\b(username|email)\b/.test(ac)) reasons.push(`autocomplete=${ac}`);
            const hint = ['name', 'id', 'placeholder', 'aria-label'].find(k => USERNAME_HINT.test(c.attributes[k] || ''));
            if (hint) reasons.push(`${hint} looks like a username`);
            const next = candidates.slice(i + 1).find(o => o.state.form === c.state.form && o.state.visible);
            if (next && next.state.type === 'password' && c.state.visible) reasons.push('precedes a password field');
            if (reasons.length) kind = 'username';
          }
          if (!kind && c.state.dialogCode === true && CODE_TYPES.has(type)
              && !Object.values(c.attributes).some(value => NOT_CODE.test(value) || SEARCH_FIELD.test(value))) {
            kind = 'code'; reasons.push('dialog asks for a sign-in code');
          }
          // Accountless entry needs one main-frame field and explicit OTP evidence. A generic code name,
          // short numeric input or a prompt in a child frame is insufficient.
          if (!frame.parent_frame_id && editable.length === 1 && editable[0] === c && !c.state.disabled
              && !c.state.readOnly && c.state.localAction !== false && CODE_TYPES.has(type) && type !== 'password' && v && v.ready !== false
              && !v.captcha && !v.signed_in && (c === transparent || reasons.includes('autocomplete=one-time-code')
                || v.otp_prompt === true && kind !== 'username'
                  && !Object.values(c.attributes).some(value => NOT_CODE.test(value) || SEARCH_FIELD.test(value))
                  && (!ac || ac === 'off' || ac === 'on'))) {
            signals.code_only = c.backend_node_id;
            if (!kind) { kind = 'code'; reasons.push(OTP_PROMPT_REASON); }
          }
          if (!kind) continue;
          const field = {
            target_id: targetId, frame_id: frame.frame_id, origin: frame.security_origin, loader_id: frame.loader_id,
            remote_address: this.addressOf(frame.frame_id, frame.loader_id),
            ...this.certificateOf(frame.frame_id, frame.loader_id),
            host_target_id: frame.host_target_id, backend_node_id: c.backend_node_id, kind, reasons,
            attributes: c.attributes, visible: !!c.state.visible, enabled: !c.state.disabled && !c.state.readOnly,
            form_index: c.state.form, max_length: c.state.maxLength > 0 ? c.state.maxLength : null,
            form_method: ['get', 'post', 'dialog', 'unset'].includes(c.state.method) ? c.state.method : null,
            form_target: ['_self', '_blank', 'other'].includes(c.state.target) ? c.state.target : null,
            ...(c.state.dialog === true ? { dialog: true } : {}),
            ...(c.state.dialog === true && c.state.dialogIndex >= 0 ? { dialog_index: c.state.dialogIndex } : {}),
            // A dialog can also hold a ZIP or quantity box that looks like a code: only one that asks for a sign-in
            // code, or whose field says so, comes before a login form.
            ...(kind === 'code' && c.state.dialog === true && (c.state.dialogCode === true || /\bone-time-code\b/.test(ac))
              ? { dialog_code: true } : {}),
          };
          fields.push(field);
          if (c === transparent && signals.code_only === c.backend_node_id) transparentField = field;
        }
        if (v && typeof v === 'object') {
          signals.error_count += Number.isInteger(v.error_count) ? v.error_count : 0;
          for (const k of ['captcha', 'passkey', 'device_approval', 'signed_in']) signals[k] = signals[k] || v[k] === true;
          if (!frame.parent_frame_id) {
            mainObserved = candidates.length === elements.length && typeof v.ready === 'boolean';
            signals.ready = v.ready !== false;     // the main document has loaded
            if (v.device_approval === true && v.device_challenge) signals.device_challenge = v.device_challenge;
          }
          frameSignals.push({ frame_id: frame.frame_id, origin: frame.security_origin, error_count: Number.isInteger(v.error_count) ? v.error_count : 0 });
        }
        await s.send('Runtime.releaseObjectGroup', { objectGroup: OBJECT_GROUP }).catch(() => {});
      }
    } finally {
      await this._release(sessions);
    }
    if (!mainObserved) signals.observation_incomplete = true;
    if (!mainObserved || !complete || visibleFields !== 1 || passwordPresent || signals.captcha
        || (transparentField && inputCount !== 1)) {
      delete signals.code_only;
      const promoted = fields.findIndex(f => f.reasons.includes(OTP_PROMPT_REASON));
      if (promoted >= 0) fields.splice(promoted, 1);
    } else if (transparentField) {
      transparentField.visible = true;
      transparentField.transparent_otp = true;
    }
    const main = frames.find(f => !f.parent_frame_id) || frames[0];
    return { target_id: targetId, loader_id: main ? main.loader_id : null, origin: main ? main.security_origin : null, fields, signals, frame_signals: frameSignals };
  }

  // page.certificate: what the tab's main frame shows of its certificate, from Chromium: whether it is a certificate
  // interstitial (an error page for an https URL whose net error is a certificate error), its host, the error, the
  // leaf's SHA-256 (null when Chromium gave no chain) and, on an interstitial, whether Chromium lets it proceed.
  async certificate({ target_id: targetId }) {
    if (!await this._pageTarget(targetId)) throw refused('target_gone');
    const s = await this.control.attachChild(targetId, 'page-certificate');
    try {
      return await this._certState(s, targetId);
    } finally {
      await s.detach();
    }
  }

  async _certState(s, targetId) {
    const { frameTree } = await s.send('Page.getFrameTree');
    const f = frameTree.frame;
    const errorPage = typeof f.url === 'string' && f.url.startsWith('chrome-error://');
    const host = httpsHost(errorPage ? f.unreachableUrl : f.url);
    const sec = host ? await visibleSecurity(s) : { error: null, leaf: null, chain: 0, certError: null };
    const interstitial = errorPage && !!host && !!sec.error && CERT_ERROR.test(sec.error);
    let overridable = null;
    if (interstitial) {
      const r = await s.send('Runtime.evaluate', { expression: FN_INTERSTITIAL, returnByValue: true }).catch(() => null);
      const v = r && r.result && r.result.value;
      overridable = !!(v && v.overridable === true && v.controller === true);
    }
    // A security answer from a document we left must never classify the next error page. Unknown/timeout stays held.
    const current = (await s.send('Page.getFrameTree')).frameTree.frame;
    if (!f.loaderId || current.loaderId !== f.loaderId || current.url !== f.url || current.unreachableUrl !== f.unreachableUrl)
      throw refused('certificate_changed', 'the document changed during its certificate read');
    return { target_id: targetId, loader_id: f.loaderId || null, interstitial, host, error: sec.error,
      leaf_sha256: sec.leaf, chain_length: sec.chain, overridable, certificate_error: sec.certError,
      document_verified: !host || sec.observed === true };
  }

  // page.cert_proceed {target_id, host, sha256}: Chromium's own proceed on the tab's certificate interstitial, in this
  // engine's session, only while the tab still shows that host and that leaf and Chromium lets it proceed. Refusals:
  // not_interstitial, host_changed, certificate_changed, not_overridable.
  async cert_proceed({ target_id: targetId, host, sha256 }) {
    if (typeof host !== 'string' || !host || typeof sha256 !== 'string' || !/^[0-9a-f]{64}$/.test(sha256))
      throw invalid('host and sha256 (64 lowercase hex digits) are required');
    if (!await this._pageTarget(targetId)) throw refused('target_gone');
    const s = await this.control.attachChild(targetId, 'page-cert-proceed');
    try {
      // This session owns the context identity. Numeric context ids may be reused after a process swap: Chromium's
      // uniqueContextId names the exact document, including a swap between our last check and Runtime.evaluate (B2).
      const contexts = new Map();
      s.on('Runtime.executionContextCreated', q => {
        const c = q.context;
        if (c && c.auxData && c.auxData.isDefault && typeof c.uniqueId === 'string') contexts.set(c.id, c);
      });
      s.on('Runtime.executionContextDestroyed', q => {
        for (const [id, c] of contexts)
          if (id === q.executionContextId || c.uniqueId === q.executionContextUniqueId) contexts.delete(id);
      });
      s.on('Runtime.executionContextsCleared', () => contexts.clear());
      await s.send('Runtime.enable');
      const { frameTree } = await s.send('Page.getFrameTree');
      const frame = frameTree.frame;
      const context = [...contexts.values()].find(c => c.auxData.frameId === frame.id);
      if (!context || !frame.loaderId) throw refused('certificate_changed', 'the warning document is no longer known');
      const now = await this._certState(s, targetId);
      const { frameTree: after } = await s.send('Page.getFrameTree');
      if (contexts.get(context.id) !== context || now.loader_id !== frame.loaderId
        || after.frame.id !== frame.id || after.frame.loaderId !== frame.loaderId)
        throw refused('certificate_changed', 'the warning document changed during its certificate check');
      if (!now.interstitial) throw refused('not_interstitial', 'the tab shows no certificate interstitial');
      if (now.host !== host) throw refused('host_changed', 'the tab shows another host');
      if (now.leaf_sha256 !== sha256) throw refused('certificate_changed', 'the tab shows another certificate');
      if (!now.overridable) throw refused('not_overridable', 'Chromium does not let this interstitial proceed');
      const result = await s.send('Runtime.evaluate', { expression: FN_PROCEED, uniqueContextId: context.uniqueId, returnByValue: true });
      if (result.exceptionDetails) throw refused('certificate_changed', 'the warning context could not proceed');
      return { proceeded: true, host, sha256, loader_id: now.loader_id };
    } catch (e) {
      if (e && e.data && e.data.refusal) throw e;
      throw refused('certificate_changed', 'the warning context is gone; nothing was proceeded');
    } finally {
      await s.detach();
    }
  }

  // page.typed_password: {typed} is true when any frame of the tab has a password field with a value, and also
  // when a frame cannot be looked at (a frame the engine cannot attach to or run in): the caller then uses
  // the longer owner-presence absence grace. Closed shadow roots are not looked into.
  async typed_password({ target_id: targetId }) {
    if (!await this._pageTarget(targetId)) throw refused('target_gone');
    const { frames, sessions, missed } = await this._frames(targetId);
    let typed = missed > 0;
    try {
      for (const frame of frames) {
        if (typed) break;
        const s = sessions.get(frame.host_target_id);
        let r;
        try {
          const contextId = await this._world(s, frame.frame_id);
          r = await s.send('Runtime.callFunctionOn', { functionDeclaration: FN_TYPED, executionContextId: contextId, returnByValue: true });
        } catch { r = null; }
        const v = r && r.result ? r.result.value : undefined;
        if (v !== false) typed = true;
      }
    } finally {
      await this._release(sessions);
    }
    const main = frames.find(f => !f.parent_frame_id) || frames[0];
    return { target_id: targetId, loader_id: main ? main.loader_id : null, typed };
  }

  // page.fill_secret: refusals are fixed codes and say nothing else; the value never leaves here
  // except as the Input.insertText parameter.
  _fillCertificate(params, expected) {
    const host = httpsHost(expected);
    if (!host) return;
    const state = this.certificateOf(params.frame_id, params.loader_id);
    if ((typeof state.certificate_error !== 'boolean' || state.certificate_state === 'unknown') && privateHost(host))
      throw refused('certificate_unknown', 'certificate_unknown');
    if (state.certificate_state === 'pending') throw refused('certificate_pending', 'certificate_pending');
    if (state.certificate_error === true || params.certificate) {
      const accepted = params.certificate;
      if (state.certificate_error !== true || !state.leaf_sha256 || !accepted
        || accepted.host !== host || accepted.sha256 !== state.leaf_sha256)
        throw refused('certificate_unaccepted', 'certificate_unaccepted');
    }
  }

  async _fieldVisible(params, expected, state) {
    if (params.transparent_otp !== true) return state.visible;
    if (params.frame_id !== params.target_id) return false;
    // Re-read the whole page for both actions. The code-only controller's earlier read is not a
    // substitute for checking the sole input, the live layout and the exact document here.
    const page = await this.login_fields({ target_id: params.target_id });
    return page.origin === expected && page.loader_id === params.loader_id
      && page.signals.code_only === params.backend_node_id
      && page.fields.some(f => f.backend_node_id === params.backend_node_id && f.frame_id === params.frame_id
        && f.transparent_otp === true && f.form_method !== 'get' && f.form_target !== 'other');
  }

  async fill_secret(params) {
    const { target_id: targetId, frame_id: frameId, backend_node_id: nodeId, expected_origin: expectedRaw, loader_id: loaderId, value } = params;
    if (typeof targetId !== 'string' || typeof frameId !== 'string' || !Number.isInteger(nodeId)
      || typeof loaderId !== 'string' || typeof value !== 'string' || !value)
      throw invalid('target_id, frame_id, loader_id (strings), backend_node_id (integer) and a non-empty value are required');
    const expected = normalizeOrigin(expectedRaw);
    if (!expected) throw invalid('expected_origin must be an http(s) origin: scheme://host[:port]');
    const key = Pages._fieldKey(params, expected);
    // A new fill must never start later, after the controller that authorized it timed out.
    if (this.fieldWrites.has(key)) throw refused('field_busy');
    const write = { attempted: false, cancelled: false };
    this.fieldWrites.set(key, write);
    write.fill = this._fillSecret(params, expected, write);
    try {
      return await write.fill;
    } finally {
      if (!write.clear) this.fieldWrites.delete(key);
    }
  }

  static _fieldKey(params, origin) {
    return JSON.stringify([params.target_id, params.frame_id, params.loader_id, params.backend_node_id, origin]);
  }

  async _fillSecret(params, expected, write) {
    const { target_id: targetId, frame_id: frameId, backend_node_id: nodeId, loader_id: loaderId, value } = params;
    const release = redact.hold(value);
    let kept = false;
    let sessions = new Map();
    const refuse = code => refused(code, code);
    try {
      if (this.captureActive()) throw refuse('capture_active');
      let info;
      try { info = await this._pageTarget(targetId); } catch (e) { if (e.data && e.data.refusal) throw refuse(e.data.refusal); throw e; }
      if (!info) throw refuse('target_gone');

      let frames;
      ({ frames, sessions } = await this._frames(targetId));
      const frame = frames.find(f => f.frame_id === frameId);
      if (!frame || frame.loader_id !== loaderId) throw refuse('navigated');
      if (frame.security_origin !== expected) throw refuse('origin_mismatch');
      this._fillCertificate(params, expected);
      const s = sessions.get(frame.host_target_id);

      const contextId = await this._world(s, frameId);
      let objectId;
      try {
        ({ object: { objectId } } = await s.send('DOM.resolveNode', { backendNodeId: nodeId, executionContextId: contextId, objectGroup: OBJECT_GROUP }));
      } catch { throw refuse('not_an_input'); }
      const { node } = await s.send('DOM.describeNode', { backendNodeId: nodeId });
      const state = (await s.send('Runtime.callFunctionOn', { functionDeclaration: FN_STATE, objectId, returnByValue: true })).result.value;
      if (!node || node.nodeName !== 'INPUT' || !state || !state.connected || !state.sameDocument || state.tag !== 'INPUT' || !FILL_TYPES.has(state.type))
        throw refuse('not_an_input');
      if (state.disabled || state.readOnly) throw refuse('disabled');
      if (!await this._fieldVisible(params, expected, state)) throw refuse('hidden');
      if (write.cancelled) throw refuse('fill_cancelled');

      await s.send('DOM.focus', { backendNodeId: nodeId });
      const sel = (await s.send('Runtime.callFunctionOn', { functionDeclaration: FN_SELECT, objectId, returnByValue: true })).result.value;
      if (!sel || !sel.focused) throw refuse('focus_failed');

      // CE's guard against a native GET submission of the field's form, before the value goes in (VIEWER2-1).
      await s.send('Runtime.callFunctionOn', { functionDeclaration: FN_GUARD, objectId, returnByValue: true });

      // Last check right before the text goes in: same document, same origin.
      const now = flattenTree((await s.send('Page.getFrameTree')).frameTree, null, frame.host_target_id, []).find(f => f.frame_id === frameId);
      if (!now || now.loader_id !== loaderId) throw refuse('navigated');
      if (now.security_origin !== expected) throw refuse('origin_mismatch');
      this._fillCertificate(params, expected);       // after every wait, immediately before the credential primitive

      if (write.cancelled) throw refuse('fill_cancelled');
      write.attempted = true;
      // Cleanup waits for Chromium's reply when possible. At the deadline the fill is still
      // treated as attempted, so cleanup can empty the field if Chromium inserted the value.
      await s.send('Input.insertText', { text: value }, INSERT_TIMEOUT_MS);
      const check = (await s.send('Runtime.callFunctionOn', { functionDeclaration: FN_VERIFY, objectId, arguments: [{ value: value.length }], returnByValue: true })).result.value;
      if (!check || !check.lengthMatches) {
        // Part of the value may be in the field (a maxlength cut it): empty it before refusing. If that cannot be
        // confirmed, the value stays held for redaction as after a fill (the caller also treats it as filled).
        const cleared = await s.send('Runtime.callFunctionOn', { functionDeclaration: FN_CLEAR, objectId, returnByValue: true }).catch(() => null);
        if (!(cleared && cleared.result && cleared.result.value && cleared.result.value.empty)) {
          this.onFilled(targetId, release);
          kept = true;
        }
        throw refuse('not_filled');
      }
      await s.send('Runtime.releaseObjectGroup', { objectGroup: OBJECT_GROUP }).catch(() => {});
      this.onFilled(targetId, release);
      kept = true;
      return { filled: true, origin: expected, frame_id: frameId };
    } catch (e) {
      if (e && e.data && e.data.refusal) throw e;
      if (write.attempted && !kept) {
        // A lost response can leave the value in the document.
        this.onFilled(targetId, release);
        kept = true;
      }
      // Before insertion, a fresh target check can still establish that nothing was filled.
      if (!write.attempted && !await this.isTarget(targetId).catch(() => null)) throw refuse('target_gone');
      this.diag(`page.fill_secret failed at an unexpected step (${(e && e.data && e.data.reason) || 'error'})`);
      throw failed('fill_failed', 'fill_failed');
    } finally {
      await this._release(sessions);
      if (!kept) release();
    }
  }

  // ---- submit and clear: the same document, origin and field checks as a fill -------------------

  static _fieldParams(params) {
    const { target_id: targetId, frame_id: frameId, backend_node_id: nodeId, loader_id: loaderId } = params;
    if (typeof targetId !== 'string' || typeof frameId !== 'string' || !Number.isInteger(nodeId) || typeof loaderId !== 'string')
      throw invalid('target_id, frame_id, loader_id (strings) and backend_node_id (integer) are required');
    const expected = normalizeOrigin(params.expected_origin);
    if (!expected) throw invalid('expected_origin must be an http(s) origin: scheme://host[:port]');
    return expected;
  }

  // Resolve the exact input in its original document. Clearing a recorded fill can still
  // empty that input if the page hid or disabled it after insertion.
  async _checkedField(params, expected, held, refuse, clearing = false) {
    const { target_id: targetId, frame_id: frameId, backend_node_id: nodeId, loader_id: loaderId } = params;
    let info;
    try { info = await this._pageTarget(targetId); } catch (e) { if (e.data && e.data.refusal) throw refuse(e.data.refusal); throw e; }
    if (!info) throw refuse('target_gone');
    const { frames, sessions } = await this._frames(targetId);
    held.sessions = sessions;
    const frame = frames.find(f => f.frame_id === frameId);
    if (!frame || frame.loader_id !== loaderId) throw refuse('navigated');
    if (frame.security_origin !== expected) throw refuse('origin_mismatch');
    const s = sessions.get(frame.host_target_id);
    const contextId = await this._world(s, frameId);
    let objectId;
    try {
      ({ object: { objectId } } = await s.send('DOM.resolveNode', { backendNodeId: nodeId, executionContextId: contextId, objectGroup: OBJECT_GROUP }));
    } catch { throw refuse('not_an_input'); }
    const { node } = await s.send('DOM.describeNode', { backendNodeId: nodeId });
    const state = (await s.send('Runtime.callFunctionOn', { functionDeclaration: FN_STATE, objectId, returnByValue: true })).result.value;
    if (!node || node.nodeName !== 'INPUT' || !state || !state.connected || !state.sameDocument
        || state.tag !== 'INPUT' || (!clearing && !FILL_TYPES.has(state.type)))
      throw refuse('not_an_input');
    if (!clearing && (state.disabled || state.readOnly)) throw refuse('disabled');
    if (!clearing && !await this._fieldVisible(params, expected, state)) throw refuse('hidden');
    return { s, objectId, frame, page: sessions.get(targetId) };
  }

  async _recheck(field, params, expected, refuse) {
    const now = flattenTree((await field.s.send('Page.getFrameTree')).frameTree, null, field.frame.host_target_id, [])
      .find(f => f.frame_id === params.frame_id);
    if (!now || now.loader_id !== params.loader_id) throw refuse('navigated');
    if (now.security_origin !== expected) throw refuse('origin_mismatch');
  }

  // page.submit: Enter in the field (trusted key events; a form's implicit submission activates its
  // default button), or the form's own submit control. `auto` (the default) presses Enter while the
  // tab is shown and uses the control while it is in the background, where Chromium drops key events
  // for a document that loaded there (a background tab without a control is refused background_tab).
  // Once a key or the control was sent, the submission may have happened: a later failure is still
  // {submitted: true}.
  async submit(params) {
    const expected = Pages._fieldParams(params);
    const asked = params.method === undefined ? 'auto' : params.method;
    if (!['auto', 'enter', 'control'].includes(asked)) throw invalid('method is auto, enter or control');
    const held = { sessions: new Map() };
    const refuse = code => refused(code, code);
    let sent = false;
    let method = asked;
    try {
      const field = await this._checkedField(params, expected, held, refuse);
      // CE's guard stopped a native GET submission of the form (its fields would have gone in the address), or emptied
      // its password entries: said, never a value. A document that already left answers nothing (false).
      const stopped = async () => {
        const r = await field.s.send('Runtime.callFunctionOn', { functionDeclaration: FN_STOPPED, objectId: field.objectId, returnByValue: true }).catch(() => null);
        return r && r.result && r.result.value === true ? { get_stopped: true } : {};
      };
      const activate = async () => {
        method = 'control';
        await this._recheck(field, params, expected, refuse);
        sent = true;
        const r = (await field.s.send('Runtime.callFunctionOn', { functionDeclaration: FN_ACTIVATE, objectId: field.objectId, returnByValue: true })).result.value;
        if (!r || !r.done) {
          sent = false;
          throw refuse(asked === 'auto' ? 'background_tab' : (r && r.why === 'no_form' ? 'no_form' : 'no_submit_control'));
        }
        return { submitted: true, method, ...await stopped() };
      };
      if (method === 'control') return await activate();
      await field.s.send('DOM.focus', { backendNodeId: params.backend_node_id });
      const focus = (await field.s.send('Runtime.callFunctionOn', { functionDeclaration: FN_FOCUSED, objectId: field.objectId, returnByValue: true })).result.value;
      if (!focus || !focus.focused) throw refuse('focus_failed');
      if (method === 'auto' && focus.visible !== true) return await activate();
      method = 'enter';
      await this._recheck(field, params, expected, refuse);
      // Keyboard input goes to the page's widget; focus decides which frame receives it.
      const key = { key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13, nativeVirtualKeyCode: 13 };
      sent = true;
      await field.page.send('Input.dispatchKeyEvent', { type: 'keyDown', ...key, text: '\r', unmodifiedText: '\r' });
      await field.page.send('Input.dispatchKeyEvent', { type: 'keyUp', ...key }).catch(() => {});
      return { submitted: true, method, ...await stopped() };
    } catch (e) {
      if (e && e.data && e.data.refusal) throw e;
      if (sent) return { submitted: true, method, note: 'the page changed while the submit was sent' };
      const still = await this.isTarget(params.target_id).catch(() => null);
      if (!still) throw refuse('target_gone');
      this.diag(`page.submit failed at an unexpected step (${(e && e.data && e.data.reason) || 'error'})`);
      throw failed('submit_failed', 'submit_failed');
    } finally {
      await this._release(held.sessions);
    }
  }

  // page.clear_field: empties a field (an aborted credential flow clears what it filled).
  async clear_field(params) {
    const expected = Pages._fieldParams(params);
    const key = Pages._fieldKey(params, expected);
    const write = this.fieldWrites.get(key) || {};
    if (write.clear) return write.clear;
    write.cancelled = true;
    write.clear = this._clearField(params, expected, write);
    this.fieldWrites.set(key, write);
    try {
      return await write.clear;
    } finally {
      this.fieldWrites.delete(key);
    }
  }

  async _clearField(params, expected, write) {
    if (write.fill) {
      await write.fill.catch(() => {});
      if (!write.attempted) throw refused('not_cleared');
    }
    const held = { sessions: new Map() };
    const refuse = code => refused(code, code);
    try {
      const field = await this._checkedField(params, expected, held, refuse, true);
      await this._recheck(field, params, expected, refuse);
      const r = (await field.s.send('Runtime.callFunctionOn', { functionDeclaration: FN_CLEAR, objectId: field.objectId, returnByValue: true })).result.value;
      if (!r || !r.empty) throw refuse('not_cleared');
      await field.s.send('Runtime.releaseObjectGroup', { objectGroup: OBJECT_GROUP }).catch(() => {});
      return { cleared: true };
    } catch (e) {
      if (e && e.data && e.data.refusal) throw e;
      const still = await this.isTarget(params.target_id).catch(() => null);
      if (!still) throw refuse('target_gone');
      this.diag(`page.clear_field failed at an unexpected step (${(e && e.data && e.data.reason) || 'error'})`);
      throw failed('clear_failed', 'clear_failed');
    } finally {
      await this._release(held.sessions);
    }
  }
}

module.exports = { Pages, normalizeOrigin, flattenTree, codeHint, leafSha256, httpsHost, visibleSecurity, CERT_ERROR,
  FN_DESCRIBE, FN_GUARD };
