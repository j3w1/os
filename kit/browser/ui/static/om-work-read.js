export function renderReleaseQueue(queue, ui) {
  if (!isObj(queue)) return '';
  const hasRows = Array.isArray(queue.rows);
  const rows = hasRows ? queue.rows.slice(0, 8).filter(isObj).map(row =>
    `<li><b>${ui.esc(cleanText(row.work, MAX_SHORT))}</b> · ${ui.esc(cleanText(row.review, MAX_SHORT))}</li>`).join('') : '';
  const state = queue.gate?.state;
  const commit = cleanText(queue.gate?.commit, MAX_SHORT).slice(0, 12);
  const gate = ['running', 'passed', 'failed', 'interrupted'].includes(state)
    ? `<p>Latest gate ${ui.esc(state)}${commit ? ` · ${ui.esc(commit)}` : ''}</p>` : '';
  if (!hasRows && !gate) return '';
  const stale = queue.stale === true ? '<p>Showing the last reported queue.</p>' : '';
  const omitted = hasRows && Number.isSafeInteger(queue.omitted) && queue.omitted > 0 ? queue.omitted : 0;
  const body = hasRows
    ? (rows ? `<ul>${rows}</ul>${omitted ? `<p>${omitted} more ${omitted === 1 ? 'candidate' : 'candidates'}</p>` : ''}`
      : (omitted ? `<p>${omitted} ${omitted === 1 ? 'candidate' : 'candidates'} omitted.</p>` : '<p>No handovers reported.</p>'))
    : '<p>Handover inventory is unavailable.</p>';
  return `<section class="panel" aria-label="Release queue" data-release-queue>
    <header class="panel-hd"><h2 class="hd-l">Release queue</h2></header>
    ${stale}${gate}${body}</section>`;
}

// Shared Workboard read helper, refusal rule, and adapter validators (#790 R6; BUILD-FIDELITY §1.4, §2.31).
// Used by Dashboard (/), Releases (/releases), and Steps (/steps, /steps/<id>).
// Every value from /api/om?view=board and /api/om?view=answers is validated here before reaching CEUI helpers.
// Zero banned HTML sinks; markup becomes DOM nodes only through CESite.nodes().

export const DAY_MS = 86_400_000;
export const REFRESH_MS = 30_000;
export const PART_LIMIT = 10;
export const PART_TEXT_LIMIT = 2000;
export const PART_LABEL_LIMIT = 200;
export const ANSWER_TEXT_LIMIT = 2400;
export const RECENT_ANSWERS_LIMIT = 5;
export const MAX_ROWS = 500;
export const MAX_TEXT = 400;
export const MAX_SHORT = 120;
export const TYPED_WORDS = new Set(['DRAINED', 'REPLACE']);
export const CONTROL_MULTI = /[\x00-\x08\x0b-\x1f\x7f\p{Cs}]/u;
export const CONTROL_SINGLE = /[\x00-\x1f\x7f\x85\u2028\u2029\p{Cs}]/u;
export const ANSWER_CONTROL = /[\x00-\x08\x0b-\x1f\p{Cs}]/u;
export const ANSWER_TITLE_CONTROL = /[\x00-\x1f\x85\u2028\u2029\p{Cs}]/u;
export const PYTHON_WS_EDGES = /^[\t\n\v\f\r \x1c-\x1f\x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+|[\t\n\v\f\r \x1c-\x1f\x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+$/g;
export const TELEGRAM_BOT_RE = /^https:\/\/t\.me\/[a-z0-9_]{2,29}bot$/i;
export const CARD_PROOF_RE = /^[a-f0-9]{64}$/;
export const CARD_SLUG_RE = /^card-[a-f0-9]{64}$/;
export const STEP_ID_RE = /^[a-z0-9][a-z0-9._-]{0,63}$/;
export const RELEASE_VERSION_RE = /^v?[0-9]{1,4}(?:\.[0-9]{1,4}){2}(?:-[0-9A-Za-z.-]{1,32})?(?:\+[0-9A-Za-z.-]{1,32})?$/;
const _BAD_PCT_RE = /%(?![0-9A-Fa-f]{2})/;
const _EVIDENCE_SEG_BAD_RE = /[/\\\x00-\x1f\x7f-\x9f]/;
const _LONE_SURROGATE_RE = /(?:^|[^\uD800-\uDBFF])[\uDC00-\uDFFF]|[\uD800-\uDBFF](?![\uDC00-\uDFFF])/;
const _utf8Encoder = new TextEncoder();

export function isValidReleaseVersion(value) {
  return typeof value === 'string' && RELEASE_VERSION_RE.test(value) && !value.includes('..');
}

export function cleanReleaseVersion(value) {
  if (!isNonBlank(value)) return '';
  const trimmed = value.trim();
  if (CONTROL_SINGLE.test(trimmed)) return '';
  if (isValidReleaseVersion(trimmed)) return trimmed;
  return cleanText(trimmed, 40);
}

export function releaseDetailHref(version) {
  return isValidReleaseVersion(version) ? `/releases/${encodeURIComponent(version)}` : '';
}

export function parseReleaseVersionPath(pathname) {
  if (typeof pathname !== 'string' || !pathname.startsWith('/releases/')) return '';
  const seg = pathname.slice('/releases/'.length);
  if (!seg || seg.includes('/') || seg.length > 128 || _BAD_PCT_RE.test(seg)) return '';
  let decoded;
  try {
    decoded = decodeURIComponent(seg);
  } catch {
    return '';
  }
  return isValidReleaseVersion(decoded) ? decoded : '';
}

export function canonicalEvidenceHref(raw) {
  if (typeof raw !== 'string' || !raw.startsWith('/files/evidence/') || raw.length > 2048) return '';
  const path = raw.split(/[?#]/, 1)[0];
  const rest = path.slice('/files/evidence/'.length);
  if (!rest) return '';
  const encoded = [];
  for (const seg of rest.split('/')) {
    if (!seg || _BAD_PCT_RE.test(seg)) return '';
    let decoded;
    try {
      decoded = decodeURIComponent(seg);
    } catch {
      return '';
    }
    if (!decoded || decoded === '.' || decoded === '..'
        || _EVIDENCE_SEG_BAD_RE.test(decoded) || _LONE_SURROGATE_RE.test(decoded)
        || _utf8Encoder.encode(decoded).length > 255) {
      return '';
    }
    encoded.push(encodeURIComponent(decoded));
  }
  return '/files/evidence/' + encoded.join('/');
}
export const DAY_KEY_RE = /^\d{4}-\d{2}-\d{2}$/;
export const STEP_TIMESTAMP_RE = /^(?!0000)\d{4}-\d{2}-\d{2}T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d{1,6})?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)$/;
export const LOCAL_PATH_RE = /^\/(?![/\\])[^\\\u0000-\u001f]*$/;
const LEGACY_ISSUE_HEAD_RE = /^#[1-9][0-9]*\s+\(/;
const LEGACY_ISSUE_SEP_RE = /^\s+·\s+/;

export function isLegacyIssueLabel(value) {
  if (!isNonBlank(value)) return false;
  const text = value.trim();
  if (CONTROL_SINGLE.test(text) || [...text].length > 160) return false;
  let pos = 0;
  let segments = 0;
  while (pos < text.length) {
    if (segments > 0) {
      const sep = LEGACY_ISSUE_SEP_RE.exec(text.slice(pos));
      if (!sep) return false;
      pos += sep[0].length;
    }
    const head = LEGACY_ISSUE_HEAD_RE.exec(text.slice(pos));
    if (!head) return false;
    pos += head[0].length;
    const innerStart = pos;
    let depth = 1;
    while (pos < text.length && depth > 0) {
      const ch = text[pos++];
      if (ch === '(') depth++;
      else if (ch === ')') depth--;
    }
    if (depth !== 0) return false;
    const inner = text.slice(innerStart, pos - 1);
    if (!/[^\s()]/.test(inner)) return false;
    segments++;
  }
  return segments > 0;
}
export const OWNER_CARD_KINDS = new Map([
  ['question', 'Question'],
  ['decision', 'Decision'],
  ['signin', 'GitHub sign-in'],
  ['github_signin', 'GitHub sign-in'],
]);

export const fmtClock = new Intl.DateTimeFormat('en-GB', { timeZone: 'Asia/Shanghai', hour: '2-digit', minute: '2-digit', hour12: false });
export const fmtDay = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit' });
export const fmtWeekday = new Intl.DateTimeFormat('en-US', { timeZone: 'Asia/Shanghai', weekday: 'short' });
export const fmtShortDate = new Intl.DateTimeFormat('en-US', { timeZone: 'Asia/Shanghai', month: 'short', day: 'numeric' });
export const fmtMonth = new Intl.DateTimeFormat('en-US', { timeZone: 'Asia/Shanghai', month: 'short' });
export const fmtDayNum = new Intl.DateTimeFormat('en-US', { timeZone: 'Asia/Shanghai', day: 'numeric' });

export function formatChartDay(ms) {
  const date = new Date(ms);
  return `${fmtWeekday.format(date)} ${fmtDayNum.format(date)} ${fmtMonth.format(date)}`;
}

// ---- primitive validators ----

export function isObj(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

export function isNonBlank(value) {
  return typeof value === 'string' && /[^\s\x1c-\x1f\x85]/.test(value);
}

export function cleanText(value, limit = MAX_TEXT) {
  if (!isNonBlank(value)) return '';
  const trimmed = value.trim();
  if (CONTROL_SINGLE.test(trimmed)) return '';
  const chars = [...trimmed];
  return chars.length <= limit ? trimmed : chars.slice(0, limit - 1).join('') + '…';
}

export function partText(value, limit, invalid) {
  return isNonBlank(value) && [...value].length <= limit && !invalid.test(value);
}

export function cleanAnswerTitle(value, limit = MAX_TEXT) {
  if (typeof value !== 'string') return '';
  const trimmed = value.replace(PYTHON_WS_EDGES, '');
  if (!trimmed || ANSWER_TITLE_CONTROL.test(trimmed)) return '';
  const chars = [...trimmed];
  return chars.length <= limit ? trimmed : chars.slice(0, limit - 1).join('') + '…';
}

export function validateAnswerText(value) {
  if (typeof value !== 'string' || ANSWER_CONTROL.test(value)) return false;
  const trimmed = value.replace(PYTHON_WS_EDGES, '');
  const len = [...trimmed].length;
  return len > 0 && len <= ANSWER_TEXT_LIMIT;
}

export function parseMs(value) {
  if (typeof value === 'number' && Number.isFinite(value) && value > 0) {
    const ms = value > 1e11 ? value : value * 1000;
    return ms >= 946_684_800_000 && ms <= 4_102_444_800_000 ? ms : NaN;
  }
  if (typeof value === 'string' && value.trim()) {
    const ms = Date.parse(value);
    return Number.isFinite(ms) && ms >= 946_684_800_000 && ms <= 4_102_444_800_000 ? ms : NaN;
  }
  return NaN;
}

export function isDayKey(key) {
  if (typeof key !== 'string' || !DAY_KEY_RE.test(key)) return false;
  const check = new Date(key + 'T12:00:00Z');
  return !Number.isNaN(check.getTime()) && check.toISOString().slice(0, 10) === key;
}

export function chinaDay(ms) {
  return fmtDay.format(new Date(ms));
}

export function chinaDayStart(ms) {
  return Date.parse(chinaDay(ms) + 'T00:00:00+08:00');
}

export function chinaClock(ms) {
  return fmtClock.format(new Date(ms));
}

export function chinaWhen(ms, nowMs) {
  if (!Number.isFinite(ms)) return '';
  const dayStart = chinaDayStart(nowMs);
  if (ms >= dayStart && ms < dayStart + DAY_MS) return chinaClock(ms);
  if (nowMs - ms >= 0 && nowMs - ms < 6 * DAY_MS) return `${fmtWeekday.format(new Date(ms))} ${chinaClock(ms)}`;
  return fmtShortDate.format(new Date(ms));
}

export function formatDuration(ms) {
  if (!Number.isFinite(ms) || ms < 0) return '';
  const mins = Math.max(0, Math.round(ms / 60_000));
  if (mins < 60) return `${mins}m`;
  if (mins < 48 * 60) {
    const h = Math.floor(mins / 60);
    const m = mins % 60;
    return m ? `${h}h ${m}m` : `${h}h`;
  }
  const d = Math.floor(mins / 1440);
  const h = Math.floor((mins % 1440) / 60);
  return h ? `${d}d ${h}h` : `${d}d`;
}

export function plural(n, one, many = one + 's') {
  return `${n} ${n === 1 ? one : many}`;
}

export function safeHttpsUrl(value) {
  if (typeof value !== 'string') return '';
  try {
    const parsed = new URL(value);
    return parsed.protocol === 'https:' ? parsed.href : '';
  } catch {
    return '';
  }
}

export function safeLocalHref(value) {
  if (!isNonBlank(value)) return '';
  const trimmed = value.trim();
  if (CONTROL_SINGLE.test(trimmed)) return '';
  if (!trimmed.startsWith('/') || trimmed.startsWith('//') || trimmed.startsWith('/\\')) return '';
  try {
    const parsed = new URL(trimmed, 'http://ce.local');
    if (parsed.origin !== 'http://ce.local') return '';
    const normalized = parsed.pathname + parsed.search + parsed.hash;
    if (!LOCAL_PATH_RE.test(normalized) || normalized.length > 512) return '';
    return normalized;
  } catch {
    return '';
  }
}

// Match om_core.os_version_key, including the legacy series before renumbering.
function osVersionKey(value) {
  if (typeof value !== 'string' || !/^v?[0-9]{1,4}(?:\.[0-9]{1,4}){2}$/.test(value)) return [];
  const [major, minor, patch] = value.replace(/^v/, '').split('.').map(Number);
  return [major === 5 && minor === 0 ? 0 : 1, major, minor, patch];
}

export function versionCmp(a, b) {
  const pa = osVersionKey(a), pb = osVersionKey(b);
  if (pa.length !== pb.length) return Math.sign(pa.length - pb.length);
  for (let i = 0; i < pa.length; i++) {
    if (pa[i] !== pb[i]) return Math.sign(pa[i] - pb[i]);
  }
  return 0;
}

export function stableFocusKey(prefix, raw) {
  const cleaned = String(raw || '').replace(/[^A-Za-z0-9._:-]+/g, '_').slice(0, 80);
  return `${prefix}:${cleaned || 'item'}`;
}

export function cardSeconds(value) {
  return typeof value === 'number' && Number.isFinite(value) && value >= 946_684_800 && value <= 4_102_444_800;
}

// ---- typed parts validator (#784) ----

export function validateTypedParts(raw, { required = false } = {}) {
  if (raw === undefined) return required ? null : [];
  if (!Array.isArray(raw) || raw.length === 0 || raw.length > PART_LIMIT) return null;
  const out = [];
  for (const part of raw) {
    if (!isObj(part) || !partText(part.text, PART_TEXT_LIMIT, CONTROL_MULTI)) return null;
    const keys = Object.keys(part);
    if (part.kind === 'instruction' && keys.length === 2) {
      out.push({ kind: 'instruction', text: part.text });
    } else if (part.kind === 'command' && keys.length === 3 && partText(part.where, PART_LABEL_LIMIT, CONTROL_SINGLE)) {
      out.push({ kind: 'command', where: part.where, text: part.text });
    } else if (part.kind === 'prompt' && keys.length === 3 && partText(part.to, PART_LABEL_LIMIT, CONTROL_SINGLE)) {
      out.push({ kind: 'prompt', to: part.to, text: part.text });
    } else {
      return null;
    }
  }
  return out;
}

// ---- Owner cards & Recent answers validators ----

export function validateOwnerCards(needs, current, nowSec, knownWorkIds, telegramUntil = undefined) {
  const cards = [];
  const failed = [];
  const notes = [];
  let telegram = '';
  let telegramUntilMs = null;
  if (needs === undefined || needs === null) {
    return { cards, failed, notice: '', telegram, telegramUntilMs, complete: false, coverage: 'unavailable' };
  }
  if (!current) {
    return { cards, failed, notice: 'Current owner cards are unavailable while the Workboard is stale.', telegram, telegramUntilMs, complete: false, coverage: 'unavailable' };
  }
  let partial = needs.coverage === 'partial';
  if (needs.coverage !== 'unavailable') {
    const provided = Array.isArray(needs.cards);
    const recognized = needs.coverage === 'complete' || needs.coverage === 'partial';
    if (!provided || !recognized) partial = true;
    const rows = provided && recognized ? needs.cards.slice(0, MAX_ROWS) : [];
    const identities = new Map();
    // Count before any visibility filters so a rejected, expired or answered duplicate
    // cannot give another row a link in this projection.
    if (provided && needs.cards.length <= MAX_ROWS) {
      for (const card of rows) {
        const id = card?.card_id;
        if (typeof id === 'string' && /^[a-f0-9]{64}$/.test(id)) {
          identities.set(id, (identities.get(id) || 0) + 1);
        }
      }
    }
    for (const card of rows) {
      const kind = isObj(card) ? OWNER_CARD_KINDS.get(card.kind) : null;
      const isSignin = kind === 'GitHub sign-in';
      const title = isObj(card) ? cleanAnswerTitle(card.title, MAX_TEXT) : '';
      const parts = isObj(card) ? validateTypedParts(card.parts) : null;
      const badFlag = isObj(card) && card.not_delivered !== undefined && typeof card.not_delivered !== 'boolean';
      const signinHref = isSignin ? safeLocalHref(card.href || '/passwords') : '';
      const badSignin = isSignin && (!signinHref || !(signinHref === '/passwords' || signinHref.startsWith('/passwords/') || signinHref.startsWith('/passwords?')));
      if (!kind || !title || badFlag || badSignin || !cardSeconds(card.opened_at) || card.opened_at > nowSec
        || (card.expires_at !== null && card.expires_at !== undefined && (!cardSeconds(card.expires_at) || card.expires_at <= card.opened_at))
        || parts === null) {
        partial = true;
        continue;
      }
      if (card.expires_at !== null && card.expires_at !== undefined && card.expires_at <= nowSec) continue;
      if (!isSignin && card.not_delivered === true) {
        failed.push({
          kind,
          title,
          openedAtMs: card.opened_at * 1000,
          expiresAtMs: card.expires_at ? card.expires_at * 1000 : null,
        });
        continue;
      }
      const options = Array.isArray(card.options)
        ? card.options.map(o => cleanText(o, 80)).filter(Boolean).slice(0, 4)
        : [];
      const workId = cleanText(card.work_id, MAX_SHORT);
      cards.push({
        kind,
        slug: identities.get(card.card_id) === 1 ? `card-${card.card_id}` : '',
        isSignin,
        href: isSignin ? signinHref : '',
        meta: isSignin ? cleanText(card.meta || card.from || '', MAX_SHORT) : '',
        title,
        openedAtMs: card.opened_at * 1000,
        expiresAtMs: card.expires_at ? card.expires_at * 1000 : null,
        from: cleanText(card.from || card.asked_by || '', MAX_SHORT),
        options,
        parts,
        proof: kind === 'Question' && typeof card.card_proof === 'string' && CARD_PROOF_RE.test(card.card_proof)
          ? card.card_proof : null,
        workId: workId && knownWorkIds.has(workId) ? workId : '',
      });
    }
    const rawUrl = typeof needs.telegram_url === 'string' ? needs.telegram_url.trim() : '';
    const deadlineValid = telegramUntil === undefined
      ? true
      : (cardSeconds(telegramUntil) && telegramUntil > nowSec);
    if (cards.some(c => !c.isSignin) && TELEGRAM_BOT_RE.test(rawUrl) && deadlineValid) {
      telegram = rawUrl;
      if (cardSeconds(telegramUntil)) telegramUntilMs = telegramUntil * 1000;
    }
  }
  if (needs.coverage === 'unavailable') notes.push('Current owner cards are unavailable.');
  else if (partial) notes.push('Some owner cards could not be verified.');
  const omitted = Number.isSafeInteger(needs.omitted_cards) && needs.omitted_cards > 0 ? needs.omitted_cards : 0;
  if (omitted > 0) notes.push(`${plural(omitted, 'card')} omitted from this view.`);
  cards.sort((a, b) => a.openedAtMs - b.openedAtMs);
  failed.sort((a, b) => a.openedAtMs - b.openedAtMs);
  const complete = needs.coverage === 'complete' && !partial && omitted === 0;
  const coverage = needs.coverage === 'unavailable' ? 'unavailable' : complete ? 'complete' : 'partial';
  return {
    cards,
    failed,
    notice: notes.join(' '),
    telegram,
    telegramUntilMs,
    complete,
    coverage,
  };
}

function answerDeliveryLabel(row) {
  const status = row.delivery_status;
  if (status === 'delivered') return 'Answered · delivered';
  if (status === 'unknown') return row.overdue === true ? 'Answered · delivery overdue' : 'Answered · outcome unknown';
  if (row.overdue === true && (status === 'pending' || status === 'undelivered')) return 'Answered · not delivered';
  if (status === 'pending') return 'Answered · pending';
  if (status === 'undelivered') return 'Answered · undelivered';
  if (status === 'unavailable') return 'Answered · delivery unavailable';
  return 'Answered';
}

export function validateRecentAnswers(payload, nowMs) {
  const proofs = new Set();
  if (!isObj(payload) || payload.ok !== true || !isObj(payload.answers)) {
    return { rows: [], total: 0, notice: '', proofs, coverage: 'unavailable', authorized: false };
  }
  const wrap = payload.answers;
  if (!['complete', 'partial', 'unavailable'].includes(wrap.coverage)) {
    return { rows: [], total: 0, notice: 'Recent answers unavailable.', proofs, coverage: 'unavailable', authorized: false };
  }
  if (wrap.coverage === 'unavailable') {
    return { rows: [], total: 0, notice: 'Recent answers unavailable.', proofs, coverage: 'unavailable', authorized: true };
  }
  const rawList = Array.isArray(wrap.answers) ? wrap.answers : null;
  if (!rawList) {
    return { rows: [], total: 0, notice: 'Recent answers unavailable.', proofs, coverage: 'unavailable', authorized: false };
  }
  const omitted = Number.isSafeInteger(wrap.omitted_answers) && wrap.omitted_answers >= 0 ? wrap.omitted_answers : 0;
  let invalidCount = 0;
  const rows = [];
  // Collect matching proofs from every valid answer independent of the five-row history display cap.
  let extraValidCount = 0;
  for (let i = 0; i < rawList.length; i++) {
    const item = rawList[i];
    if (!isObj(item) || !validateAnswerText(item.answer)) {
      invalidCount++;
      continue;
    }
    const answeredMs = parseMs(item.answered_at);
    if (!Number.isFinite(answeredMs) || answeredMs > nowMs + 60_000) {
      invalidCount++;
      continue;
    }
    if (typeof item.card_proof === 'string' && CARD_PROOF_RE.test(item.card_proof)) {
      proofs.add(item.card_proof);
    }
    if (rows.length >= MAX_ROWS) {
      extraValidCount++;
      continue;
    }
    const title = cleanAnswerTitle(item.title, MAX_TEXT) || 'Question title unavailable';
    rows.push({
      time: chinaWhen(answeredMs, nowMs),
      title,
      answer: item.answer,
      delivery: answerDeliveryLabel(item),
      sortMs: answeredMs,
    });
  }
  rows.sort((a, b) => b.sortMs - a.sortMs);
  const total = rows.length + extraValidCount + omitted;
  const partial = wrap.coverage === 'partial' || payload.state === 'partial' || invalidCount > 0;
  const notice = partial ? 'Some recent answers could not be verified.' : '';
  return {
    rows: rows.slice(0, RECENT_ANSWERS_LIMIT),
    total,
    notice,
    proofs,
    coverage: partial ? 'partial' : 'complete',
    authorized: true,
  };
}

export function validateInboxPosts(raw, limit) {
  if (!Array.isArray(raw) || limit <= 0) return [];
  const out = [];
  for (const item of raw) {
    if (out.length >= limit) break;
    if (!isObj(item)) continue;
    const rawHref = typeof item.href === 'string' ? item.href.trim() : '';
    if (rawHref.startsWith('/files/evidence/') && !canonicalEvidenceHref(rawHref)) continue;
    const href = safeLocalHref(rawHref);
    const title = cleanText(item.title, 256);
    if (!href || !title) continue;
    if (href.startsWith('/files/evidence/') && !canonicalEvidenceHref(href)) continue;
    const post = { href, title };
    for (const key of ['plan', 'sub', 'age', 'note']) {
      if (item[key] === undefined) continue;
      const val = cleanText(item[key], 256);
      if (val) post[key] = val;
    }
    out.push(post);
  }
  return out;
}

export function extractUsageSummary(usage, current, nowMs) {
  if (!current || !isObj(usage) || !Array.isArray(usage.providers)) return undefined;
  const isLiveProvider = p => {
    if (!isObj(p) || p.stale === true || p.available === false || p.weekly?.expired === true) return false;
    if (typeof p.used_percent !== 'number' || !Number.isFinite(p.used_percent)
      || p.used_percent < 0 || p.used_percent > 100) return false;
    for (const deadline of [p.fresh_until, p.resets_at, p.weekly?.resets_at]) {
      if (deadline === undefined || deadline === null) continue;
      const ms = parseMs(deadline);
      if (!Number.isFinite(ms) || ms <= nowMs) return false;
    }
    return true;
  };
  const claude = usage.providers.find(p => isObj(p) && p.provider === 'claude');
  const provider = claude ?? usage.providers.find(isLiveProvider);
  return isLiveProvider(provider) ? Math.round(provider.used_percent) : undefined;
}

// ---- Shared 14-day chart (shipped, awaiting publication) & Awaiting publication (D93, D94; Dashboard and Releases) ----

function isCeDevRow(row) {
  if (!isObj(row)) return false;
  const product = cleanText(row.product, 80);
  const repo = cleanText(row.repo, 80);
  if (product) return product === 'OS';
  if (repo) return repo === 'os';
  return true;
}

function normalizePublication(value) {
  return value === 'published' || value === 'prepared' ? value : value === 'unknown' ? 'unknown' : '';
}

function collectReleaseGapFlags(build) {
  const allGaps = [
    ...(Array.isArray(build?.gaps) ? build.gaps : []),
    ...(Array.isArray(build?.release_history?.gaps) ? build.release_history.gaps : []),
  ].filter(g => typeof g === 'string');
  const omittedRows = Number.isSafeInteger(build?.release_rows_omitted) && build.release_rows_omitted > 0
    ? build.release_rows_omitted
    : 0;
  const historyUnavailable = allGaps.some(g =>
    /^Release history:\s*unavailable/i.test(g)
    || /^Release notes:\s*canonical train unavailable$/i.test(g.trim())
    || /^Release notes:\s*cached reading (?:unavailable|timestamp is in the future)/i.test(g),
  );
  const notesRetainedStale = Boolean(build?.release_notes_retained)
    || allGaps.some(g =>
      /^Release notes:\s*canonical train unavailable;/i.test(g)
      || /^Release notes:\s*(?:cached reading stale|last refresh failed;\s*showing cached reading)/i.test(g),
    );
  const notesUnavailable = historyUnavailable || notesRetainedStale;
  const snapshotStale = build?.stale === true || allGaps.some(g =>
    /^Release readings:\s*stale snapshot/i.test(g),
  );
  const notesTruncatedTail = allGaps.some(g =>
    /^Release notes:\s*(?:\d+\s+entries omitted|heading limit reached)/i.test(g),
  );
  const notesCorrupted = allGaps.some(g =>
    /^Release notes:\s*(?:some dated entries unavailable|ambiguous duplicate versions|current train VERSION has no unique dated note|malformed dated headings)/i.test(g),
  );
  const catalogTruncatedTail = omittedRows > 0
    || allGaps.some(g => /^Release catalog:.*omitted to fit/i.test(g));
  const catalogRetainedStale = allGaps.some(g =>
    /^Release catalog(?::|\s+unavailable;).*showing last (?:verified|retained) catalog/i.test(g)
    || /^Release catalog:\s*(?:cached reading stale|last refresh failed;\s*showing cached reading)/i.test(g),
  );
  const catalogUnavailable = allGaps.some(g =>
    /^Release catalog(?:\s+unavailable|:.*(?:unavailable|failed))/i.test(g),
  );
  const pubGap = allGaps.some(g => /^Release publication:/i.test(g));
  return {
    // Only then may a page say which releases are shipped and which are awaiting publication.
    placeKnown: !pubGap && !notesCorrupted && !notesUnavailable && !snapshotStale,
    historyUnavailable,
    notesRetainedStale,
    notesUnavailable,
    snapshotStale,
    notesTruncatedTail,
    notesCorrupted,
    catalogTruncatedTail,
    catalogRetainedStale,
    catalogUnavailable,
    pubGap,
  };
}

export function collectCeReleaseEvidence(build, ceRows = []) {
  const gaps = collectReleaseGapFlags(build);
  const notesFresh = !gaps.notesUnavailable;
  const catalogRetained = gaps.catalogRetainedStale || gaps.catalogUnavailable;
  const preparedVerified = gaps.placeKnown;
  const byVersion = new Map();
  const unversioned = [];
  const addRow = (raw, { requireCeTag = false, authoritativePub = false } = {}) => {
    if (!isObj(raw)) return;
    if (requireCeTag) {
      const product = cleanText(raw.product, 80);
      const repo = cleanText(raw.repo, 80);
      if (product !== 'OS' && repo !== 'os') return;
    } else if (!isCeDevRow(raw)) {
      return;
    }
    const version = cleanText(raw.version, 40);
    const date = isDayKey(raw.date) ? raw.date : '';
    const atMs = Number.isFinite(raw.atMs) ? raw.atMs : parseMs(raw.at);
    const label = normalizePublication(raw.publication);
    const publication = label === 'prepared' && (!preparedVerified || (catalogRetained && !authoritativePub))
      ? 'unknown' : label;
    if (!version) {
      if (date) unversioned.push({ version: '', date, atMs, publication });
      return;
    }
    const existing = byVersion.get(version);
    if (!existing) {
      byVersion.set(version, {
        version,
        date,
        atMs,
        publication,
        _pubLocked: Boolean(authoritativePub && publication),
      });
      return;
    }
    if (!existing.date && date) existing.date = date;
    // Always preserve exact commit timestamps from catalog rows independently of publication precedence.
    if (!Number.isFinite(existing.atMs) && Number.isFinite(atMs)) existing.atMs = atMs;
    if (authoritativePub && publication) {
      existing.publication = publication;
      existing._pubLocked = true;
    } else if (!existing._pubLocked
      && (existing.publication !== 'published' && existing.publication !== 'prepared')
      && (publication === 'published' || publication === 'prepared')) {
      existing.publication = publication;
    }
  };

  const notes = Array.isArray(build?.release_history?.notes) ? build.release_history.notes : [];
  const catalogRows = Array.isArray(build?.release_rows) ? build.release_rows : [];
  const callerRows = Array.isArray(ceRows) ? ceRows : [];

  if (notesFresh) {
    // Fresh release_history.notes supersede stale retained catalog publication labels while keeping catalog timestamps.
    for (const note of notes) addRow(note, { requireCeTag: false, authoritativePub: true });
    for (const row of catalogRows) addRow(row, { requireCeTag: true });
    for (const row of callerRows) addRow(row, { requireCeTag: false });
  } else if (!catalogRetained) {
    // Retained notes are not equivalent to fresh evidence; prefer non-retained catalog rows if present.
    for (const row of callerRows) addRow(row, { requireCeTag: false });
    for (const row of catalogRows) addRow(row, { requireCeTag: true });
    for (const note of notes) addRow(note, { requireCeTag: false });
  } else {
    for (const note of notes) addRow(note, { requireCeTag: false });
    for (const row of catalogRows) addRow(row, { requireCeTag: true });
    for (const row of callerRows) addRow(row, { requireCeTag: false });
  }

  return [
    ...[...byVersion.values()].map(({ _pubLocked, ...rest }) => rest),
    ...unversioned,
  ];
}

/** Publication state from saved release notes. */
export function computeOnTrain(ceRows, build, nowMs = Date.now()) {
  const none = status => ({
    known: false, exact: false, status, count: null, oldestAge: '',
    text: `Publication status ${status}`, kpiText: `publication status ${status}`,
  });
  const gaps = collectReleaseGapFlags(build);
  const history = isObj(build?.release_history) ? build.release_history : null;
  const tip = cleanText(history?.train_version, 40);
  if (gaps.historyUnavailable || !tip) return none('unavailable');
  if (!gaps.placeKnown) return none('uncertain');

  const evidence = collectCeReleaseEvidence(build, ceRows).filter(row => row.version);
  const prepared = evidence.filter(row => row.publication === 'prepared');
  const count = prepared.length;
  // Older rows can be omitted, so the count is whole only when it reaches down to a shipped release.
  const exact = evidence.some(row => row.publication === 'published')
    && evidence.every(row => row.publication === 'published' || row.publication === 'prepared')
    && evidence.some(row => row.version === tip);
  if (!exact && count === 0) return none('uncertain');
  if (count === 0) {
    return { known: true, exact, count, oldestAge: '', text: 'Nothing waiting', kpiText: '0 awaiting publication' };
  }
  const oldestAge = exact && prepared.every(row => Number.isFinite(row.atMs) && row.atMs <= nowMs)
    ? formatDuration(nowMs - Math.min(...prepared.map(row => row.atMs))) : '';
  return {
    known: true, exact, count, oldestAge,
    text: `Awaiting publication: ${exact ? '' : 'at least '}${count} prepared, not shipped yet${oldestAge ? ` · oldest ${oldestAge}` : ''}`,
    kpiText: `${count}${exact ? '' : '+'} awaiting publication`,
  };
}

export function buildInstallSeries(build, nowMs) {
  const rows = Array.isArray(build?.shipped_14d) ? build.shipped_14d : [];
  const byDay = new Map(rows.slice(0, 14).filter(row => isObj(row) && isDayKey(row.date)).map(row => [row.date, row]));
  const count = n => Number.isSafeInteger(n) && n >= 0 && n <= 10_000 ? n : null;
  const todayStart = chinaDayStart(nowMs);
  const { placeKnown } = collectReleaseGapFlags(build);
  const days = Array.from({ length: 14 }, (_, i) => {
    const dayMs = todayStart - (13 - i) * DAY_MS + 12 * 3600_000;
    const key = chinaDay(dayMs);
    const row = byDay.get(key);
    const partial = row?.dev_lower_bound === true || (i === 13 && build?.stale === true);
    const dev = partial && row?.dev === 0 ? null : count(row?.dev);
    const total = dev ?? count(row?.released);
    const train = placeKnown ? count(row?.train) : null;
    return { key, label: key.slice(8, 10), full: formatChartDay(dayMs), dev, total,
      lowerBound: dev !== null && partial,
      edge: count(row?.edge), train: total === null || train === null ? null : Math.min(train, total) };
  });
  const today = days.at(-1);
  const lowerBound = days.some(d => d.dev === null || d.lowerBound);
  const bestDev = Math.max(...days.map(d => d.dev ?? 0));
  const busiestIndex = !lowerBound && bestDev > 0 ? days.findIndex(d => d.dev === bestDev) : -1;
  const bestDay = Math.max(...days.map(d => Math.max(d.total ?? 0, d.edge ?? 0)));
  return { days, lowerBound, bestDay, busiestIndex,
    total14: days.reduce((total, d) => total + (d.dev ?? 0), 0),
    today: today.dev ?? 0, todayKnown: today.dev !== null, todayLowerBound: today.lowerBound };
}

export function formatShippedSummary(shipped) {
  const today = shipped.todayKnown ? `${shipped.todayLowerBound ? 'at least ' : ''}${shipped.today} today` : 'no install data today';
  const total = `${shipped.total14} recorded on dev · ${today}`;
  return shipped.lowerBound ? `${total} · install history incomplete` : total;
}

export function renderShippedBarChart(shipped, {
  id = 'shipped14d',
  caption = '',
  withTable = true,
  numbersOpen = false,
  busy = '',
} = {}) {
  const C = globalThis.CEUI;
  const { days, bestDay, busiestIndex } = shipped;
  const count = days.length;
  const top = Math.max(8, Math.ceil(bestDay / 4) * 4);
  const step = top / 4;
  const ticks = [0, step, 2 * step, 3 * step, top];
  const pct = v => +(v / top * 100).toFixed(2);
  const chartCaption = caption || `Releases shipped per day, last ${count} days`;
  const summaryText = formatShippedSummary(shipped);

  // j3w1, Dec 25: the bar tells shipped releases (s1) from those still awaiting publication (s3). Labels on today and the
  // busiest day only (D93/D94), focusable role="img" bars with data-tip, hatched no-data days, folded table.
  const said = (value, lowerBound = false) => value === null ? 'no data' : lowerBound ? `at least ${value}` : String(value);
  const place = d => !d.total ? '' : d.train === null ? ' · shipped or awaiting publication: not known'
    : ` · ${d.total - d.train} shipped, ${d.train} awaiting publication`;
  const barName = (d, i) => `${d.full}: ${d.dev === null && d.total ? `${d.total} released · ` : ''}dev installs: ${said(d.dev, d.lowerBound)}${place(d)} · edge installs recorded: ${said(d.edge)}${i === count - 1 ? ' · today' : ''}${i === busiestIndex ? ' · busiest' : ''}`;
  const seg = (cls, value) => value > 0 ? `<div class="fbar-seg ${cls}" style="height:${pct(value)}%"></div>` : '';
  const cols = days.map((d, i) => {
    const isToday = i === count - 1;
    const isBusiest = i === busiestIndex;
    const cls = `fbar-col ship-col${isToday ? ' is-today' : ''}${isBusiest ? ' is-busiest' : ''}${d.total === null ? ' is-nodata' : d.total === 0 ? ' is-zero' : ''}`;
    const valLabel = `${d.total}${d.lowerBound ? '+' : ''}`;
    const body = d.total === null
      ? '<div class="ship-nodata"></div>'
      : d.total === 0
        ? ''
        : `<div class="fbar-stack">${isToday || isBusiest ? `<span class="fbar-val">${valLabel}</span>` : ''}${d.train === null ? seg('s4', d.total) : seg('s3', d.train) + seg('s1', d.total - d.train)}</div>`;
    const edge = d.edge > 0 ? `<span class="ship-edge-mark" aria-hidden="true" style="bottom:${pct(d.edge)}%"></span>` : '';
    const tip = barName(d, i);
    const dayFocusId = stableFocusKey(`${id}-day`, d.key);
    return `<div class="${cls}" role="img" tabindex="0" aria-label="${C.esc(tip)}" data-tip="${C.esc(tip)}" data-tip-tap="1" data-ship-day="${C.esc(d.key)}" data-focus-id="${C.esc(dayFocusId)}">${body}${edge}</div>`;
  }).join('');

  const grid = `grid-template-columns:var(--g) repeat(${count},minmax(0,1fr))`;
  const cellHtml = (value, lowerBound = false) => (
    value === null
      ? '<span aria-hidden="true">—</span><span class="vh">no data</span>'
      : lowerBound
        ? `${value}<span aria-hidden="true">+</span><span class="vh"> or more</span>`
        : String(value)
  );
  const tableRow = (label, swatch, value) => `<tr><th scope="row"><span class="rh">${swatch ? `<i class="ch-sw ${swatch}"></i>` : ''}<span class="rh-n">${label}</span></span></th>${days.map((d, i) => `<td${i === count - 1 ? ' class="is-today"' : ''}>${value(d)}</td>`).join('')}</tr>`;
  const tableRows = tableRow('dev', '', d => cellHtml(d.dev, d.lowerBound))
    + tableRow('shipped', 's1', d => cellHtml(d.train === null ? null : d.total - d.train))
    + tableRow('awaiting publication', 's3', d => cellHtml(d.train))
    + tableRow('edge', 's2', d => cellHtml(d.edge));
  const legend = [['s1', 'shipped'], ['s3', 'awaiting publication'],
    ...(days.some(d => d.total && d.train === null) ? [['s4', 'not known']] : []), ['s2', 'edge installs']];
  const tableHtml = withTable
    ? `<details class="disc ship-nums"${numbersOpen ? ' open' : ''}><summary data-focus-id="ship-nums-summary"><span>Show numbers</span></summary><table class="chart-tbl aligned"><caption class="vh">${C.esc(chartCaption)}</caption><colgroup><col class="c-g">${days.map(() => '<col>').join('')}</colgroup>
      <thead><tr><th scope="col" class="c-h">day</th>${days.map((d, i) => `<th scope="col"${i === count - 1 ? ' class="is-today"' : ''}><abbr title="${C.esc(d.full)}">${C.esc(d.label)}</abbr></th>`).join('')}</tr></thead>
      <tbody>${tableRows}</tbody></table></details>`
    : '';

  return `<div class="fchart ship-chart" data-fluid-chart="${C.esc(id)}" style="--gut:66px;--gut-n:54px"${busy ? ' aria-busy="true"' : ''}>
    ${busy ? `<div class="chart-busy-bar"><span>${C.sg('working')} ${C.esc(busy)}</span><span>old data stays visible</span></div>` : ''}
    <div class="fchart-plot" role="group" aria-label="${C.esc(`${chartCaption}: ${summaryText}`)}" style="${grid}">
      <div class="fy" aria-hidden="true">${ticks.map(t => `<span style="bottom:${pct(t)}%">${t}</span>`).join('')}</div>
      <div class="fgrid" aria-hidden="true">${ticks.slice(1).map(t => `<i style="bottom:${pct(t)}%"></i>`).join('')}</div>
      ${cols}
    </div>
    <div class="fchart-axis ship-axis" aria-hidden="true" style="${grid}"><span></span>${days.map((d, i) => `<span${i === count - 1 ? ' class="is-today"' : ''}>${C.esc(d.label)}</span>`).join('')}</div>
    <div class="fchart-legend">${legend.map(([cls, name]) => `<span class="fchart-leg-i"><i class="ch-sw ${cls}"></i><span>${name}</span></span>`).join('')}</div>
    ${tableHtml}
  </div>`;
}

// ---- Guarded reads & R3 refusal rule (one copy for Dashboard, Releases and Steps) ----

export async function guardedGetJson(path, csrf, signal) {
  const res = await fetch(path, {
    method: 'GET',
    credentials: 'same-origin',
    cache: 'no-store',
    redirect: 'error',
    headers: { 'X-OM-CSRF': csrf },
    signal,
  });
  if (!res.ok) throw Object.assign(new Error(`GET ${path} failed (${res.status})`), { status: res.status });
  return res.json();
}

export function isAbortError(error) {
  return Boolean(error && (error.name === 'AbortError' || error.code === 20));
}

export function isAuthStatus(status) {
  return status === 401 || status === 403;
}

/**
 * Create an independent two-read Workboard controller (/api/om?view=board and /api/om?view=answers).
 *
 * Refusal rule (R3, a2.1, a7.1):
 * - A 401 or 403 on EITHER read immediately aborts its sibling, evicts cached payloads, latches
 *   `authDenied = true`, and notifies the page so every action and inbox count is withdrawn at once.
 * - While `authDenied` is latched, a later partial success (one 200 with a 503), a 503, or a local
 *   expiry keeps `authDenied = true` and actions withdrawn until ONE refresh cycle succeeds on EVERY
 *   read (both board and answers return 200 in the same cycle).
 */
export function createWorkReader({
  csrf = '',
  isConnected = () => true,
  onChange = () => {},
  onStatusChange = () => {},
  onPageHide = () => {},
} = {}) {
  let generation = 0;
  let boardController = null;
  let answersController = null;
  let boardInFlight = false;
  let answersInFlight = false;
  let hasCompletedBoardRead = false;
  let lastBoardPayload = null;
  let lastAnswersPayload = null;
  let lastBoardState = 'pending'; // pending | ok | transient_error | denied
  let lastAnswersState = 'pending'; // pending | ok | transient_error | denied
  let authDenied = false;
  let hiddenEvicted = false;
  let needsFreshAnswers = false;
  let lastGoodClock = '';
  let lastGoodAtMs = NaN;

  // Staged payloads during recovery from a 401/403 refusal: neither commits until both succeed.
  let recoveryGen = -1;
  let recoveryBoard = null;
  let recoveryAnswers = null;
  let recoveryFailed = false;

  const abortInFlight = () => {
    boardController?.abort();
    answersController?.abort();
    boardController = null;
    answersController = null;
    boardInFlight = false;
    answersInFlight = false;
  };

  const getState = () => ({
    boardPayload: authDenied ? null : lastBoardPayload,
    answersPayload: authDenied ? null : lastAnswersPayload,
    boardState: lastBoardState,
    answersState: lastAnswersState,
    boardInFlight,
    answersInFlight,
    authDenied,
    needsFreshAnswers,
    lastGoodClock,
    lastGoodAtMs,
    readFailed: lastBoardState === 'transient_error',
    answersFailed: lastAnswersState === 'transient_error',
  });

  const handleAuthDenial = gen => {
    if (gen !== generation) return;
    generation++;
    abortInFlight();
    authDenied = true;
    lastBoardState = 'denied';
    lastAnswersState = 'denied';
    lastBoardPayload = null;
    lastAnswersPayload = null;
    recoveryGen = -1;
    recoveryBoard = null;
    recoveryAnswers = null;
    recoveryFailed = false;
    onChange(getState(), Date.now());
  };

  const tryCommitRecovery = gen => {
    if (!authDenied || gen !== recoveryGen || recoveryFailed) return;
    if (!recoveryBoard || !recoveryAnswers) return;
    const now = Date.now();
    authDenied = false;
    hasCompletedBoardRead = true;
    lastBoardPayload = recoveryBoard;
    lastAnswersPayload = recoveryAnswers;
    lastBoardState = 'ok';
    lastAnswersState = 'ok';
    needsFreshAnswers = false;
    lastGoodClock = chinaClock(now);
    lastGoodAtMs = now;
    recoveryGen = -1;
    recoveryBoard = null;
    recoveryAnswers = null;
    recoveryFailed = false;
    onChange(getState(), now);
  };

  const refresh = ({ forceFresh = false } = {}) => {
    if (!isConnected()) return Promise.resolve();
    const gen = generation;
    const recovering = authDenied;
    if (recovering && !boardInFlight && !answersInFlight) {
      recoveryGen = gen;
      recoveryBoard = null;
      recoveryAnswers = null;
      recoveryFailed = false;
    }
    const useFresh = forceFresh || hasCompletedBoardRead || recovering;
    const boardPath = useFresh ? '/api/om?view=board&fresh=1' : '/api/om?view=board';

    let boardPromise = Promise.resolve();
    if (!boardInFlight) {
      boardInFlight = true;
      const controller = new AbortController();
      boardController = controller;
      onStatusChange(getState());
      boardPromise = guardedGetJson(boardPath, csrf, controller.signal).then(
        payload => {
          if (gen !== generation) return;
          boardInFlight = false;
          if (boardController === controller) boardController = null;
          if (authDenied) {
            if (gen === recoveryGen && !recoveryFailed) {
              recoveryBoard = payload;
              tryCommitRecovery(gen);
            }
            if (authDenied) onStatusChange(getState());
            return;
          }
          hasCompletedBoardRead = true;
          lastBoardPayload = payload;
          lastBoardState = 'ok';
          const now = Date.now();
          lastGoodClock = chinaClock(now);
          lastGoodAtMs = now;
          onChange(getState(), now);
        },
        error => {
          if (isAbortError(error) || gen !== generation) return;
          boardInFlight = false;
          if (boardController === controller) boardController = null;
          if (isAuthStatus(error?.status)) {
            handleAuthDenial(gen);
            return;
          }
          if (authDenied) {
            if (gen === recoveryGen) {
              recoveryFailed = true;
              recoveryBoard = null;
              recoveryAnswers = null;
            }
            onChange(getState(), Date.now());
            return;
          }
          hasCompletedBoardRead = true;
          lastBoardState = 'transient_error';
          onChange(getState(), Date.now());
        },
      );
    }

    let answersPromise = Promise.resolve();
    if (!answersInFlight) {
      answersInFlight = true;
      const controller = new AbortController();
      answersController = controller;
      answersPromise = guardedGetJson('/api/om?view=answers', csrf, controller.signal).then(
        payload => {
          if (gen !== generation) return;
          answersInFlight = false;
          if (answersController === controller) answersController = null;
          if (authDenied) {
            if (gen === recoveryGen && !recoveryFailed) {
              recoveryAnswers = payload;
              tryCommitRecovery(gen);
            }
            if (authDenied) onStatusChange(getState());
            return;
          }
          lastAnswersPayload = payload;
          lastAnswersState = 'ok';
          needsFreshAnswers = false;
          if (lastBoardPayload && !authDenied) onChange(getState(), Date.now());
          else onStatusChange(getState());
        },
        error => {
          if (isAbortError(error) || gen !== generation) return;
          answersInFlight = false;
          if (answersController === controller) answersController = null;
          if (isAuthStatus(error?.status)) {
            handleAuthDenial(gen);
            return;
          }
          if (authDenied) {
            if (gen === recoveryGen) {
              recoveryFailed = true;
              recoveryBoard = null;
              recoveryAnswers = null;
            }
            onChange(getState(), Date.now());
            return;
          }
          lastAnswersState = 'transient_error';
          if (lastBoardPayload && !authDenied) onChange(getState(), Date.now());
          else onStatusChange(getState());
        },
      );
    }

    return Promise.all([boardPromise, answersPromise]).then(() => undefined);
  };

  const evictForPageHide = () => {
    generation++;
    abortInFlight();
    lastAnswersPayload = null;
    lastAnswersState = authDenied ? 'denied' : 'pending';
    hiddenEvicted = true;
    needsFreshAnswers = true;
    recoveryGen = -1;
    recoveryBoard = null;
    recoveryAnswers = null;
    recoveryFailed = false;
    onPageHide(getState());
  };

  const handlePageShow = event => {
    if (!isConnected()) return;
    if (event?.persisted || hiddenEvicted) {
      hiddenEvicted = false;
      needsFreshAnswers = true;
      generation++;
      abortInFlight();
      lastAnswersPayload = null;
      lastAnswersState = authDenied ? 'denied' : 'pending';
      lastBoardState = authDenied ? 'denied' : 'pending';
      refresh({ forceFresh: true });
    }
  };

  const dispose = () => {
    generation++;
    abortInFlight();
  };

  return {
    refresh,
    getState,
    evictForPageHide,
    handlePageShow,
    dispose,
    isAuthDenied: () => authDenied,
  };
}

// ---- CSP-safe CSSOM geometry helper & selection fallback ----

export function replaceWithCssom(element, markup, allowedProps = /^(height|width|left|bottom|--gut|--gut-n|grid-template-columns|align-self|padding-top|min-height|margin-top)$/) {
  // Carried chart/timeline/step helpers serialize layout geometry as style attributes.
  // Convert to CSSOM before inserting through CESite.nodes() so style-src 'self' holds.
  const fragment = window.CESite.nodes(markup.replace(/ style="([^"]*)"/g, ' data-om-geometry="$1"'));
  for (const node of fragment.querySelectorAll('[data-om-geometry]')) {
    for (const declaration of node.dataset.omGeometry.split(';')) {
      const idx = declaration.indexOf(':');
      if (idx <= 0) continue;
      const name = declaration.slice(0, idx).trim();
      const value = declaration.slice(idx + 1).trim();
      if (allowedProps.test(name)) {
        node.style.setProperty(name, value);
      }
    }
    node.removeAttribute('data-om-geometry');
  }
  element.replaceChildren(fragment);
}

export function selectTextNode(node) {
  if (!node || typeof window.getSelection !== 'function' || typeof document.createRange !== 'function') return;
  try {
    const range = document.createRange();
    range.selectNodeContents(node);
    const sel = window.getSelection();
    sel?.removeAllRanges();
    sel?.addRange(range);
  } catch {
    // Ignore selection errors in headless/restricted contexts.
  }
}

const COPY_FEEDBACK_MS = 1500;
const SVG_NS = 'http://www.w3.org/2000/svg';
const copyFeedbackTimers = new WeakMap();
const copyFeedbackState = new WeakMap();

function copyGlyphPath(ok) {
  const path = document.createElementNS(SVG_NS, 'path');
  path.setAttribute('d', ok ? 'M3 8.5l3 3 7-7' : 'M4 4l8 8M12 4l-8 8');
  return path;
}

export function showCopyFeedback(btn, ok, opts = {}) {
  if (!btn) return;
  const statusEl = opts.statusEl || null;
  const sourceEl = opts.sourceEl || null;
  const prevTimer = copyFeedbackTimers.get(btn);
  if (prevTimer != null) clearTimeout(prevTimer);
  let saved = copyFeedbackState.get(btn);
  if (!saved) {
    const iconEl = btn.querySelector('svg.ic');
    saved = {
      iconClass: iconEl ? iconEl.getAttribute('class') || 'ic' : null,
      iconNodes: iconEl ? Array.from(iconEl.childNodes, n => n.cloneNode(true)) : null,
      hadTitle: btn.hasAttribute('title'),
      title: btn.getAttribute('title'),
    };
    copyFeedbackState.set(btn, saved);
  }
  const curIcon = btn.querySelector('svg.ic');
  if (curIcon) {
    curIcon.setAttribute('class', `${saved.iconClass} ${ok ? 't-ok' : 't-danger'}`);
    curIcon.replaceChildren(copyGlyphPath(ok));
  }
  btn.removeAttribute(ok ? 'data-copy-failed' : 'data-copied');
  btn.setAttribute(ok ? 'data-copied' : 'data-copy-failed', '');
  if (ok) {
    btn.setAttribute('title', 'Copied');
  } else {
    if (saved.hadTitle) btn.setAttribute('title', saved.title);
    else btn.removeAttribute('title');
    if (sourceEl) selectTextNode(sourceEl);
  }
  if (statusEl) statusEl.textContent = ok ? 'Copied' : 'Copy failed: select the text and copy it';
  copyFeedbackTimers.set(btn, setTimeout(() => {
    copyFeedbackTimers.delete(btn);
    const st = copyFeedbackState.get(btn);
    copyFeedbackState.delete(btn);
    if (!btn.isConnected) return;
    btn.removeAttribute('data-copied');
    btn.removeAttribute('data-copy-failed');
    if (st) {
      if (st.hadTitle) btn.setAttribute('title', st.title);
      else btn.removeAttribute('title');
      const activeIcon = btn.querySelector('svg.ic');
      if (activeIcon && st.iconNodes != null) {
        activeIcon.setAttribute('class', st.iconClass);
        activeIcon.replaceChildren(...st.iconNodes.map(n => n.cloneNode(true)));
      }
    }
  }, COPY_FEEDBACK_MS));
}
export function renderPriorityQueue(queue, ui) {
  if (!isObj(queue) || !Array.isArray(queue.rows)) return '';
  const rows = queue.rows.slice(0, 20).filter(row => isObj(row) && typeof row.work === 'string');
  const details = rows.map(row => {
    const level = ['now', 'next', 'later'].includes(row.priority) ? `priority:${row.priority}` : 'priority unavailable';
    const position = Number.isSafeInteger(row.position) && row.position > 0 ? ` · position ${row.position}` : '';
    const reason = ui.esc(cleanText(row.reason, MAX_SHORT));
    const work = cleanText(row.work, MAX_SHORT);
    const label = /^#[1-9][0-9]{0,6}$/.test(work)
      ? `${work} (${cleanText(row.title, 200) || 'Title unavailable'})` : work;
    return `<li><b>${ui.esc(label)}</b> · ${level}${position} · ${reason}${row.resume === true ? ' · resume' : ''}</li>`;
  }).join('');
  const stale = queue.stale === true ? '<p>Showing the last reported queue.</p>' : '';
  const more = Number.isSafeInteger(queue.omitted) && queue.omitted > 0 ? `<p>${queue.omitted} more waiting</p>` : '';
  return `<section class="panel" aria-label="Priority queue" data-priority-queue>
    <header class="panel-hd"><h2 class="hd-l">Priority queue</h2></header>
    ${stale}${details ? `<ul>${details}</ul>` : '<p>No waiting items reported.</p>'}${more}</section>`;
}
