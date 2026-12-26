'use strict';
// Defense in depth for page.fill_secret. The engine never writes a filled value anywhere itself.
// On top of that, every chunk written to stdout or stderr is checked and any occurrence of a value
// the engine filled is replaced, while the fill runs and, after a successful fill, for as long as
// its tab is open (the engine releases it when the tab closes; HOLD_MS only bounds the timer) plus
// a short grace period. That covers what Playwright writes, what an agent's page snapshot shows
// (Playwright MCP prints input values, password fields included), a page that echoes the value,
// page-reading cdp.send calls, and the tab's network log: a page's own navigation (a login form's
// POST and its redirect) keeps the request log, so the submitted body stays readable there, as a
// form or URL encoding of the value. MCP sessions also run their written files through scrubFile().

const fs = require('node:fs');

const GRACE_MS = 10_000;
// The tab's lifetime: setTimeout's longest delay (about 24.8 days); a longer one would fire at once.
const HOLD_MS = 2 ** 31 - 1;
const MIN_LENGTH = 4;   // shorter values would mangle unrelated output; they are still never written
const MARK = '[REDACTED]';

const held = new Map();     // token -> the value's variants, longest first
let nextToken = 1;

// application/x-www-form-urlencoded, as a submitted form and URLSearchParams write it: what
// encodeURIComponent leaves, but !'()~ percent-encoded too, and a space as +.
function formEncode(text) {
  return encodeURIComponent(text).replace(/[!'()~]/g, c => '%' + c.charCodeAt(0).toString(16).toUpperCase()).replace(/%20/g, '+');
}

function variants(value) {
  // The raw value and JSON string contents through four escaping layers: up to two in a page's
  // echoed value, one in a snapshot name or quoted text, and one in RpcServer.write. Also the value
  // and its first JSON form URL-encoded (encodeURIComponent, with %20 or + for a space) and
  // form-encoded, with upper- or lowercase hex digits: a form POST, a query string, a JSON body sent
  // in one. Longest first, so a shorter one never splits a longer one.
  const json = JSON.stringify(value).slice(1, -1);
  const out = new Set([value, json]);
  let outputJson = json;
  for (let depth = 2; depth <= 4; depth++) {
    outputJson = JSON.stringify(outputJson).slice(1, -1);
    out.add(outputJson);
  }
  for (const v of [value, json]) {
    let uri;
    try { uri = encodeURIComponent(v); } catch { continue; }    // a lone surrogate: no URL encoding exists
    const form = formEncode(v);
    for (const e of [uri, uri.replace(/%20/g, '+'), form, form.replace(/\+/g, '%20')]) {
      out.add(e);
      out.add(e.replace(/%[0-9A-F]{2}/g, m => m.toLowerCase()));
    }
  }
  return [...out].sort((a, b) => b.length - a.length);
}

// The value stays held until every release of it ran, plus GRACE_MS. release.share() gives another release of
// the same value (a tab that the filled tab opened holds it too): the value goes only when both are released.
const NONE = () => {};
NONE.share = () => NONE;

function hold(value) {
  if (typeof value !== 'string' || value.length < MIN_LENGTH) return NONE;
  const token = nextToken++;
  held.set(token, variants(value));
  let holders = 0;
  let timer = null;
  const make = () => {
    holders++;
    if (timer) { clearTimeout(timer); timer = null; }
    let released = false;
    const release = () => {
      if (released) return;
      released = true;
      if (--holders === 0) {
        timer = setTimeout(() => held.delete(token), GRACE_MS);
        timer.unref();
      }
    };
    release.share = () => (held.has(token) ? make() : NONE);
    return release;
  };
  return make();
}

function count() { return held.size; }

function scrub(text) {
  if (!held.size) return text;
  for (const list of held.values()) {
    for (const v of list) {
      if (text.includes(v)) text = text.split(v).join(MARK);
    }
  }
  return text;
}

function guardStream(stream) {
  const write = stream.write.bind(stream);
  stream.write = (chunk, encoding, cb) => {
    if (!held.size) return write(chunk, encoding, cb);
    if (typeof encoding === 'function') { cb = encoding; encoding = undefined; }
    const text = typeof chunk === 'string' ? chunk : Buffer.from(chunk).toString('utf8');
    return write(scrub(text), 'utf8', cb);
  };
}

function scrubFile(file) {
  if (!held.size) return false;
  let text;
  try {
    const bytes = fs.readFileSync(file);
    // Scrub text regardless of its suffix. Binary artifacts must keep their original bytes.
    text = new TextDecoder('utf-8', { fatal: true }).decode(bytes);
  } catch { return false; }
  const clean = scrub(text);
  if (clean === text) return false;
  fs.writeFileSync(file, clean);
  return true;
}

module.exports = { hold, scrub, scrubFile, guardStream, count, MARK, GRACE_MS, HOLD_MS };
