'use strict';
// Login-form detection on plain descriptors, so it runs the same in a page and under Node.
//
// A field descriptor: {type, name, id, autocomplete, placeholder, ariaLabel, label, visible, disabled,
// readOnly, inputMode, maxLength}. classifyField says what one field is; classifyGroup what a form (or
// the form-less inputs of a document) is, and which of its fields hold the username and the password.
// isErrorIndicator and isFailureText judge whether an element on the page reports a failed login; isCodeField
// and humanStep whether the login still asks for a one-time code or a step only a person can do (as the
// engine's page.login_fields judges them, kit/browser/engine/lib/pages.js).

(function (root) {
  const SKIP_TYPES = new Set(['hidden', 'submit', 'button', 'reset', 'image', 'checkbox', 'radio', 'file', 'range',
                              'color', 'date', 'datetime-local', 'month', 'week', 'time', 'number', 'search']);
  const TEXT_TYPES = new Set(['text', 'email', 'tel', '']);

  const USERNAME_WORDS = /(^|[^a-z])(user(name)?|usr|login|log_?in|e-?mail|mail|account|acct|identifier|ident|userid|uid|signin|sign_?in|benutzer(name)?|nutzer|correo|usuario|courriel)([^a-z]|$)/i;
  const OTP_WORDS = /(^|[^a-z])(otp|one.?time|2fa|mfa|totp|verification.?code|verify.?code|auth(entication)?.?code|security.?code|passcode|pin)([^a-z]|$)/i;
  const NOT_USERNAME_WORDS = /(^|[^a-z])(search|query|captcha|coupon|promo|zip|postal|city|street|address|first.?name|last.?name|given.?name|family.?name|full.?name|company|subject|message|comment|newsletter)([^a-z]|$)/i;

  function tokens(autocomplete) {
    return String(autocomplete || '').toLowerCase().split(/\s+/).filter(Boolean);
  }

  function words(d) {
    return [d.name, d.id, d.placeholder, d.ariaLabel, d.label].filter(Boolean).join(' ').replace(/([a-z])([A-Z])/g, '$1 $2');
  }

  // {role: 'username' | 'password' | 'new-password' | 'otp' | null, strong: boolean}
  function classifyField(d) {
    const type = String(d.type || 'text').toLowerCase();
    const ac = tokens(d.autocomplete);
    const text = words(d);
    if (type === 'password') {
      if (ac.includes('new-password')) return { role: 'new-password', strong: true };
      if (ac.includes('one-time-code') || OTP_WORDS.test(text)) return { role: 'otp', strong: ac.includes('one-time-code') };
      return { role: 'password', strong: ac.includes('current-password') };
    }
    if (SKIP_TYPES.has(type) || !TEXT_TYPES.has(type)) return { role: null, strong: false };
    // A password field whose show-password toggle made it text keeps its autocomplete.
    if (ac.includes('current-password')) return { role: 'password', strong: true };
    if (ac.includes('new-password')) return { role: 'new-password', strong: true };
    if (ac.includes('one-time-code')) return { role: 'otp', strong: true };
    if (ac.includes('username') || ac.includes('email')) return { role: 'username', strong: true };
    if (OTP_WORDS.test(text)) return { role: 'otp', strong: false };
    if (NOT_USERNAME_WORDS.test(text)) return { role: null, strong: false };
    if (type === 'email') return { role: 'username', strong: true };
    if (USERNAME_WORDS.test(text)) return { role: 'username', strong: false };
    return { role: null, strong: false };
  }

  function usable(d) {
    return d.visible && !d.disabled && !d.readOnly;
  }

  // What a group of fields is, given in document order:
  //   {kind: 'login' | 'password-step' | 'username-first' | 'signup' | 'change-password' | null,
  //    username: index | null, password: index | null, hiddenUsername: index | null}
  // 'login' and 'password-step' are watched after a submission; a 'username-first' step's username is remembered.
  // hiddenUsername is a username field nobody types in, read for a save offer.
  function classifyGroup(fields) {
    const roles = fields.map(classifyField);
    const visible = (i) => usable(fields[i]);
    const idx = (pred) => roles.map((r, i) => (pred(r, i) ? i : -1)).filter((i) => i >= 0);
    const current = idx((r, i) => r.role === 'password' && visible(i));
    const fresh = idx((r, i) => r.role === 'new-password' && visible(i));
    const usernames = idx((r, i) => r.role === 'username' && visible(i));
    // A username the page shows but does not let anyone type (hidden, or read-only on a password step).
    const hidden = idx((r, i) => r.role === 'username' && !visible(i) && r.strong);
    const result = { kind: null, username: null, password: null, hiddenUsername: hidden.length ? hidden[0] : null };

    if (fresh.length) {
      // Sign-up or change-password forms are left alone: they are not logins to offer.
      result.kind = current.length ? 'change-password' : 'signup';
      return result;
    }
    if (current.length >= 2) {
      // Two current-looking passwords without hints: a new password and its confirmation.
      const hinted = current.filter((i) => roles[i].strong);
      if (hinted.length !== 1) {
        result.kind = 'signup';
        return result;
      }
      current.splice(0, current.length, hinted[0]);
    }
    if (current.length === 1) {
      const p = current[0];
      result.password = p;
      const before = usernames.filter((i) => i < p);
      const strongBefore = before.filter((i) => roles[i].strong);
      let u = strongBefore.length ? strongBefore[strongBefore.length - 1] : before.length ? before[before.length - 1] : null;
      if (u === null) {
        // No named username: the last visible text or email field right before the password.
        for (let i = p - 1; i >= 0; i--) {
          const t = String(fields[i].type || 'text').toLowerCase();
          if (!visible(i)) continue;
          if (TEXT_TYPES.has(t) && roles[i].role === null && !NOT_USERNAME_WORDS.test(words(fields[i]))) u = i;
          break;
        }
      }
      result.username = u;
      result.kind = u === null ? 'password-step' : 'login';
      return result;
    }
    // No password: a username-first step has exactly one username field and few other text fields.
    const texts = idx((r, i) => visible(i) && TEXT_TYPES.has(String(fields[i].type || 'text').toLowerCase()));
    if (usernames.length === 1 && texts.length <= 2 && (roles[usernames[0]].strong || texts.length === 1)) {
      result.kind = 'username-first';
      result.username = usernames[0];
    }
    return result;
  }

  const ERROR_NAMES = /(^|[\s_-])(error|errors|err|invalid|danger|alert-danger|alert-error|failure|failed|fail|incorrect|wrong|warning-login|login-error|form-error|field-error|has-error|is-invalid)([\s_-]|$)/i;
  const FAILURE_TEXT = /\b(incorrect|invalid|wrong|failed|failure|not (?:be )?(?:recogni[sz]ed|found|valid|correct|match)|doesn'?t match|does not match|try again|unable to (?:sign|log)|could(?: not|n'?t) (?:sign|log|verify)|denied|locked|too many attempts)\b/i;

  function isFailureText(text) {
    const t = String(text || '').trim();
    return t.length >= 2 && t.length <= 300 && FAILURE_TEXT.test(t);
  }

  // An element that reports a failed login: {role, ariaLive, className, id, text, visible}. An alert role
  // or an assertive live region counts when it appears after a submission; on a page just loaded
  // (`strict`) only an error name or failure words count, since banners often carry role=alert.
  function isErrorIndicator(d, strict) {
    const text = String(d.text || '').trim();
    if (!d.visible || text.length < 2 || text.length > 300) return false;
    if (!strict && (d.role === 'alert' || d.ariaLive === 'assertive')) return true;
    if (ERROR_NAMES.test(String(d.className || '') + ' ' + String(d.id || ''))) return true;
    return isFailureText(text);
  }

  // A one-time code field: autocomplete one-time-code, an otp/code/2fa-like name, or a short numeric field
  // that does not say it is a username (the engine's rules), or what classifyField calls an OTP field.
  const CODE_WORDS = new Set(['otp', 'totp', 'hotp', '2fa', 'mfa', 'tfa', 'code', 'passcode', 'pin', 'verification', 'verify', 'onetime']);
  const NOT_CODE = /zip|postal|post[-_ ]?code|promo|coupon|voucher|discount|gift|country|area|referral|invite|captcha/i;
  const USERNAME_HINT = /user|e-?mail|login|account|ident|phone/i;
  const CODE_TYPES = new Set(['text', 'tel', 'number', 'password', '']);

  function codeHint(text) {
    if (typeof text !== 'string' || !text || NOT_CODE.test(text)) return false;
    const parts = text.replace(/([a-z0-9])([A-Z])/g, '$1 $2').toLowerCase().replace(/one[-_ ]?time/g, 'onetime')
      .replace(/two[-_ ]?factor/g, '2fa').split(/[^a-z0-9]+/);
    return parts.some((w) => CODE_WORDS.has(w));
  }

  function isCodeField(d) {
    const type = String(d.type || 'text').toLowerCase();
    if (!CODE_TYPES.has(type)) return false;
    const ac = tokens(d.autocomplete);
    if (ac.includes('one-time-code') || classifyField(d).role === 'otp') return true;
    if (type === 'password') return false;
    const hints = [d.name, d.id, d.placeholder, d.ariaLabel];
    if (hints.some(codeHint)) return true;
    const max = Number(d.maxLength);
    return String(d.inputMode || '').toLowerCase() === 'numeric' && max >= 1 && max <= 10
      && !hints.some((h) => USERNAME_HINT.test(h || '')) && !ac.some((t) => t === 'username' || t === 'email' || t === 'tel');
  }

  // A step only a person can do, from what the page shows (its visible text and frame addresses):
  // 'captcha', 'passkey', 'device_approval', or null.
  const CAPTCHA_FRAME = /recaptcha\/api2\/(anchor|bframe)|hcaptcha|challenges\.cloudflare\.com|arkoselabs|funcaptcha|captcha/i;
  const CAPTCHA_TEXT = /\b(captcha|i'?m not a robot|verify (that )?you('| a)re (a )?human)\b/i;
  const PASSKEY_TEXT = /\b(passkey|security key|use your (security )?key|touch your (security )?key|insert your (security )?key|webauthn|windows hello|face id|touch id)\b/i;
  const DEVICE_TEXT = /\b(check your (phone|device)|approve (this |the )?(sign[- ]?in|login|request)|tap (yes|approve)|we sent a (notification|prompt)|open the [a-z ]{1,30} app to (approve|confirm)|confirm (it'?s|that it'?s) you on)\b/i;

  function humanStep(page) {
    const text = String((page && page.text) || '').slice(0, 50000);
    const frames = (page && page.frames) || [];
    if (frames.some((src) => CAPTCHA_FRAME.test(String(src)) && !/size=invisible|checkbox-invisible/i.test(String(src)))
        || CAPTCHA_TEXT.test(text)) return 'captcha';
    if (PASSKEY_TEXT.test(text)) return 'passkey';
    if (DEVICE_TEXT.test(text)) return 'device_approval';
    return null;
  }

  // A short, nonsecret name for a form's structure: never a value.
  function formSignature(form) {
    const parts = [String(form.method || 'get').toLowerCase(), String(form.action || '')];
    for (const f of form.fields || []) parts.push([f.type, f.name || f.id || '', f.autocomplete || ''].join(':'));
    let h = 0x811c9dc5;
    const text = parts.join('|');
    for (let i = 0; i < text.length; i++) {
      h ^= text.charCodeAt(i);
      h = Math.imul(h, 0x01000193) >>> 0;
    }
    return 'f1:' + h.toString(16).padStart(8, '0');
  }

  const api = { classifyField, classifyGroup, isErrorIndicator, isFailureText, isCodeField, humanStep, formSignature };
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.CEPMFields = api;
})(typeof globalThis !== 'undefined' ? globalThis : this);
