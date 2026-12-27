// Dashboard adapter for the carried Work page (BUILD-FIDELITY §1.4, §2.15–2.16, §2.31, §7; #789).
// Imports shared Workboard reads, refusal rule, and validators from ce-work-read.js (#790 R6).
// All HTML reaches the page only through CESite.nodes().

import {
  DAY_MS,
  MAX_ROWS,
  MAX_SHORT,
  MAX_TEXT,
  RECENT_ANSWERS_LIMIT,
  REFRESH_MS,
  STEP_ID_RE,
  STEP_TIMESTAMP_RE,
  TYPED_WORDS,
  buildInstallSeries,
  chinaClock,
  chinaDay,
  chinaDayStart,
  chinaWhen,
  cleanReleaseVersion,
  cleanText,
  collectCeReleaseEvidence,
  computeOnTrain,
  createWorkReader,
  fmtShortDate,
  formatDuration,
  formatShippedSummary,
  isDayKey,
  isLegacyIssueLabel,
  isObj,
  renderReleaseQueue,
  parseMs,
  renderPriorityQueue,
  plural,
  releaseDetailHref,
  renderShippedBarChart,
  replaceWithCssom,
  safeHttpsUrl,
  safeLocalHref,
  selectTextNode,
  showCopyFeedback,
  stableFocusKey,
  validateInboxPosts,
  validateOwnerCards,
  validateRecentAnswers,
  validateTypedParts,
  versionCmp,
} from './ce-work-read.js';
import { countWorkingAgents, extractBoardWorkState, formatAskedBy, openWorkInbox } from './ce-work-pages.js';

export { safeLocalHref, validateTypedParts, validateOwnerCards, validateRecentAnswers };

const CARD_ROW_LIMIT = 5;
export const LAST_LOOKED_COOKIE = 'ce_workboard_last_looked';
const MIN_VALID_EPOCH_MS = 946_684_800_000;
const SINCE_EVENTS_LIMIT = 200;
const WORK_OMISSION_RE = /^(Board(?: page)?): (\d+) work omitted to fit the reply$/;
const WORK_READ_GAP_RE = /^(?:(?:Pod|Pod pane activity|Work records|Work status reports|GitHub|Orca):|Board: unknown$)/;
const WAITING_READ_INCOMPLETE = 'The Workboard read may be missing open items.';
const MIN_WAIT_SCROLL_HEIGHT = 80;
const MIN_ANS_SCROLL_HEIGHT = 140;
const POD_WAIT_STALE_MS = 30 * 60 * 1000;
const POD_WAIT_VALUE_LIMIT = 120;
const POD_WAIT_MAX_ITEMS = 4096;
const POD_WAIT_TYPES = new Set(['release', 'owner', 'designer', 'issue', 'parked']);
const POD_WAIT_OWNER_ANSWERS = new Set(['unverified', 'verified', 'open', 'unavailable']);
const POD_WAIT_OWNER_ID_RE = /^oq-[0-9a-f]{24}$/;
const POD_WAIT_WARNINGS = new Set(['card not delivered']);
const POD_WAIT_OBJ_RE = /^[a-z0-9][a-z0-9._-]{0,79}$/;
const POD_WAIT_INVALID_CHAR_RE = /[\s\p{Zl}\p{Zp}\p{Zs}\p{Cc}\p{Cf}\p{Cs}]/u;

const WORK_STATES = new Map(Object.entries({
  'waiting on you': 'you', 'needs you': 'you', 'needs-you': 'you',
  'in review': 'review', 'in-review': 'review', review: 'review',
  working: 'working', blocked: 'blocked', failed: 'failed', interrupted: 'failed',
  silent: 'silent', paused: 'paused', delivered: 'delivered', cleaned: 'cleaned',
  queued: 'queued', open: 'open', done: 'done', idle: 'idle', waiting: 'waiting',
  unknown: 'unknown', notice: 'notice', superseded: 'superseded',
}));
const STAGE_STATES = new Map(Object.entries({
  working: 'working', paused: 'paused', idle: 'idle', done: 'done',
  next: 'queued', backlog: 'open', you: 'you', rejected: 'rejected',
}));
const STAGE_LANES = new Map(Object.entries({
  working: 'now', paused: 'now', idle: 'now', you: 'now',
  next: 'next', backlog: 'open', done: 'done',
}));
const SEGMENT_STATES = new Map(Object.entries({
  working: 'working', running: 'working', starting: 'working',
  'in-review': 'review', 'in review': 'review', review: 'review',
  delivered: 'delivered', cleaned: 'delivered', done: 'delivered',
  failed: 'failed', blocked: 'failed', interrupted: 'failed',
  queued: 'queued', recorded: 'queued', sending: 'queued',
  requested: 'queued', planned: 'queued', 'cancel-requested': 'queued',
  idle: 'idle',
  waiting: 'waiting', 'needs-you': 'waiting', 'needs you': 'waiting',
  'waiting on you': 'waiting', paused: 'waiting',
}));
const SINCE_TONES = new Set(['ok', 'warn', 'danger', 'info', 'working', 'review', 'neutral', 'queued']);
const FLOW_STAGE_KEYS = Object.freeze(['open', 'queued', 'working', 'in review', 'delivered', 'closed 7d']);
const PLACE_LINKS = Object.freeze([
  ['work', 'Work', 'work-opt1', '/'],
  ['browser', 'Browser', 'globe', '/browser'],
  ['phone', 'Phone', 'phone', '/phone'],
]);

const ui = () => globalThis.CEUI;

function formatMedianMinutes(mins) {
  if (!Number.isFinite(mins) || mins <= 0) return '';
  const total = Math.round(mins);
  return total >= 60 ? `${Math.floor(total / 60)}h ${String(total % 60).padStart(2, '0')}m` : `${total}m`;
}

function formatWaitAge(ageMs) {
  if (!Number.isFinite(ageMs) || ageMs < 0) return '';
  if (ageMs < 60_000) return '<1m';
  const mins = Math.floor(ageMs / 60_000);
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

export function validatePodWaits(raw, current, nowMs) {
  const unavailable = { status: 'unavailable', items: [], omitted: 0 };
  if (!current || !isObj(raw) || raw.status !== 'ok') return unavailable;
  if (!Array.isArray(raw.items) || raw.items.length > POD_WAIT_MAX_ITEMS) return unavailable;
  const omitted = raw.omitted === undefined ? 0 : raw.omitted;
  if (omitted !== 0) return unavailable;
  const out = [];
  const seen = new Map();
  for (const entry of raw.items) {
    if (!isObj(entry)) return unavailable;
    const objective = typeof entry.objective === 'string' ? entry.objective : '';
    const type = typeof entry.type === 'string' ? entry.type : '';
    const value = typeof entry.value === 'string' ? entry.value : '';
    const at = entry.at;
    const repo = entry.repository === undefined || entry.repository === null ? '' : entry.repository;
    const rawOwnerAnswer = entry.owner_answer;
    const hasWarning = entry.warning !== undefined;
    const warning = hasWarning ? entry.warning : '';
    if (!POD_WAIT_OBJ_RE.test(objective)
      || !POD_WAIT_TYPES.has(type)
      || !value || [...value].length > POD_WAIT_VALUE_LIMIT || POD_WAIT_INVALID_CHAR_RE.test(value)
      || typeof at !== 'number' || !Number.isFinite(at) || at <= 0 || at >= 1e11
      || typeof repo !== 'string' || [...repo].length > 120 || /[\x00-\x1f\x7f\p{Cs}]/u.test(repo)
      || (hasWarning && (type !== 'owner' || typeof warning !== 'string' || !POD_WAIT_WARNINGS.has(warning)))) {
      return unavailable;
    }
    if (rawOwnerAnswer !== undefined) {
      if (type !== 'owner' || !POD_WAIT_OWNER_ID_RE.test(value)
        || typeof rawOwnerAnswer !== 'string' || !POD_WAIT_OWNER_ANSWERS.has(rawOwnerAnswer)) {
        return unavailable;
      }
    }
    const key = `${repo}\0${objective}\0${type}\0${value}`;
    const sig = `${at}\0${rawOwnerAnswer ?? ''}\0${warning}`;
    if (seen.has(key)) {
      if (seen.get(key) !== sig) return unavailable;
      continue;
    }
    seen.set(key, sig);
    const rawAgeMs = nowMs - at * 1000;
    const ageMs = Math.max(0, rawAgeMs);
    out.push({
      objective,
      repository: repo,
      type,
      value,
      at,
      age: formatWaitAge(ageMs),
      stale: rawAgeMs > POD_WAIT_STALE_MS,
      ownerAnswer: rawOwnerAnswer ?? null,
      ...(warning ? { warning } : {}),
    });
  }
  return { status: 'ok', items: out, omitted };
}

// ---- typed parts (#784, R2) ----

function copyButton(label, { focusId = '', disarmed = false, ariaLabel = '' } = {}) {
  const C = ui();
  const focusAttr = focusId ? ` data-focus-id="${C.esc(focusId)}"` : '';
  const ariaAttr = ariaLabel ? ` aria-label="${C.esc(ariaLabel)}"` : '';
  const disAttr = disarmed ? ' disabled aria-disabled="true"' : '';
  return `<button type="button" class="btn sm part-copy-btn" data-dashboard-copy${focusAttr}${ariaAttr}${disAttr}>${C.ic('copy', 'ic-sm')}<span class="part-copy-lbl">${C.esc(label)}</span></button>`;
}

export function stepParts(parts, { focusPrefix = '', disarmed = false } = {}) {
  const C = ui();
  const validated = Array.isArray(parts) && parts.length === 0 ? [] : validateTypedParts(parts);
  if (!validated || !validated.length) return '';
  return validated.map((part, idx) => {
    const focusId = focusPrefix ? `${focusPrefix}:copy:${idx}` : '';
    if (part.kind === 'instruction') {
      return `<div class="part-inst" data-part="instruction">${part.text.split('\n').map(C.esc).join('<br>')}</div>`;
    }
    if (part.kind === 'command') {
      const word = part.text.trim();
      if (TYPED_WORDS.has(word)) {
        return `<div class="typed-word-callout" data-part="command" data-typed-word="1"><span>Type this yourself · ${C.esc(part.where)}</span><kbd class="typed-w">${word}</kbd></div>`;
      }
      return `<div class="part-cmd" data-part="command"><div class="part-cmd-hd"><span class="part-cmd-where">Run <b>${C.esc(part.where)}</b></span></div><div class="part-cmd-box code-row"><code class="part-cmd-code" data-dashboard-copy-text>${C.esc(part.text)}</code>${copyButton('Copy command', { focusId, disarmed })}</div></div>`;
    }
    const promptLabel = `Copy prompt · for ${part.to}`;
    return `<div class="part-prompt" data-part="prompt"><div class="part-prompt-hd"><span class="part-prompt-to">For ${C.esc(part.to)}</span>${copyButton(promptLabel, { focusId, disarmed, ariaLabel: promptLabel })}</div><blockquote class="part-prompt-prose" data-dashboard-copy-text>${C.esc(part.text)}</blockquote></div>`;
  }).join('');
}

function summarizeParts(parts) {
  if (!Array.isArray(parts) || !parts.length) return '';
  let inst = 0;
  let cmd = 0;
  let typed = 0;
  let prompt = 0;
  for (const p of parts) {
    if (p.kind === 'instruction') inst++;
    else if (p.kind === 'command') {
      if (TYPED_WORDS.has(p.text.trim())) typed++;
      else cmd++;
    } else if (p.kind === 'prompt') prompt++;
  }
  return [
    inst && plural(inst, 'instruction'),
    cmd && plural(cmd, 'command'),
    prompt && plural(prompt, 'prompt'),
    typed && plural(typed, 'typed word'),
  ].filter(Boolean).join(', ');
}

// ---- Queue and holds panel (§2.16, C30) ----

function validateQueueRow(row) {
  if (!isObj(row)) return null;
  const work = cleanText(row.work, MAX_SHORT);
  if (!work) return null;
  const holder = cleanText(row.holder, MAX_SHORT) || 'Unassigned';
  const why = cleanText(row.why, MAX_TEXT) || 'On hold';
  const since = cleanText(row.since, 40) || '';
  let dependency = null;
  if (isObj(row.dependency)) {
    const depWork = cleanText(row.dependency.work, MAX_SHORT);
    const depHref = safeLocalHref(row.dependency.href);
    if (depWork && depHref) dependency = { work: depWork, href: depHref };
  }
  return { id: cleanText(row.id, MAX_SHORT), work, holder, why, since, dependency };
}

function queueReason(row, byId, selectableIds, fallback) {
  const words = cleanText(row.report_blocker || row.unblocker || row.report_reason || row.blocker || row.why, MAX_TEXT);
  const ref = words.match(/(?:^|\s)(?:([a-z0-9_.-]+))?#([1-9]\d*)(?![\w-])/i);
  const target = ref && byId.get((ref[1] || row.repo) + '#' + ref[2]);
  if (!target || target.id === row.id || !selectableIds?.has(target.id)) {
    return { why: words || fallback, dependency: null };
  }
  return {
    why: words.replace(ref[0], ' ').replace(/\s+/g, ' ').trim() || fallback,
    dependency: { work: formatWorkLabel(target), href: '/#row=' + encodeURIComponent(target.id) },
  };
}

function queueGroup(name, description, rows) {
  if (!rows.length) return '';
  const C = ui();
  const items = rows.map(({ id, work, holder, why, since, dependency }, index) => {
    const rowAttr = id ? ` data-dashboard-row="${C.esc(id)}" data-focus-id="${C.esc(stableFocusKey('qh-row', id))}" tabindex="-1"` : '';
    const depFocus = id ? ` data-focus-id="${C.esc(stableFocusKey('qh-dep', id))}"` : '';
    const link = dependency ? ` <a href="${C.url(dependency.href)}"${depFocus}>${C.esc(dependency.work)}</a>` : '';
    return `<div class="qh-row"${rowAttr}><span class="qh-n">${index + 1}</span><span class="qh-w">${C.iss(work)}</span><span class="qh-h">${C.esc(holder)}</span><span class="qh-y">${C.esc(why)}${link}</span><span class="qh-s">${C.esc(since)}</span></div>`;
  }).join('');
  return `<div class="qh-grp"><b>${C.esc(name)}</b><span>${C.esc(description)}</span></div>${items}`;
}

export function queueHolds(paused, queued, { open = false, partial = false, omitted = 0 } = {}) {
  const C = ui();
  const safePaused = Array.isArray(paused) ? paused.map(validateQueueRow).filter(Boolean) : [];
  const safeQueued = Array.isArray(queued) ? queued.map(validateQueueRow).filter(Boolean) : [];
  const rows = queueGroup('Paused', 'On hold until work can resume', safePaused)
    + queueGroup('Queued', 'Waiting for a turn or another item', safeQueued);
  const partialAttr = partial ? ' data-work-partial="1"' : '';
  const hdRight = partial
    ? `<span class="hd-r"><span>${C.esc(omitted > 0 ? `partial · ${plural(omitted, 'work item')} omitted` : 'partial read')}</span></span>`
    : '';
  const partialNotice = partial && rows
    ? `<p class="dash-notice" role="status">${C.esc(omitted > 0 ? `Partial list: ${plural(omitted, 'work item')} omitted to fit this reply.` : 'Partial list: some work items were omitted to fit this reply.')}</p>`
    : '';
  const emptyText = partial
    ? `No queued or paused items in this partial read${omitted > 0 ? ` (${plural(omitted, 'work item')} omitted to fit)` : ''}.`
    : 'Nothing is queued or paused';
  return `<section class="panel qh" id="queue-holds" aria-labelledby="queue-holds-title" data-queue-holds${partialAttr}${open ? '' : ' hidden'}><header class="panel-hd"><h2 class="hd-l" id="queue-holds-title">Queue and holds</h2>${hdRight}</header>${partialNotice}${rows ? `<div class="qh-list"><div class="qh-row qh-head" aria-hidden="true"><span>#</span><span>Work</span><span>Held by</span><span>Why</span><span>Since</span></div>${rows}</div>` : `<p class="empty">${C.esc(emptyText)}</p>`}</section>`;
}

// ---- Work row & Timeline projection (#745) ----

function workState(row) {
  const rawStatus = typeof row.status === 'string' ? row.status.trim().toLowerCase() : '';
  const status = rawStatus ? WORK_STATES.get(rawStatus) : '';
  if (status === 'unknown') return 'unknown';
  if (status === 'working' && (row.report_state === 'delivered' || row.report_state === 'failed')
    && parseMs(row.report_at) >= (parseMs(row.work_at) || 0)) {
    return row.report_state;
  }
  if (status) return status;
  const stage = typeof row.stage === 'string' ? STAGE_STATES.get(row.stage) : '';
  return stage || 'unknown';
}

function uiTone(state) {
  if (state === 'review') return 'review';
  if (state === 'working') return 'working';
  if (state === 'delivered' || state === 'cleaned' || state === 'done') return 'ok';
  if (state === 'failed' || state === 'blocked') return 'danger';
  if (state === 'you' || state === 'silent') return 'warn';
  if (state === 'queued' || state === 'waiting') return 'queued';
  return 'neutral';
}

function stateWord(state) {
  if (state === 'review') return 'in review';
  if (state === 'you') return 'waiting on j3w1';
  if (state === 'done' || state === 'superseded') return 'closed';
  return state || 'unknown';
}

function segmentClass(rawState) {
  if (typeof rawState !== 'string') return 'neutral';
  const norm = rawState.trim().toLowerCase().replaceAll('_', '-');
  return SEGMENT_STATES.get(norm) || 'neutral';
}

function formatWorkLabel(row) {
  const id = cleanText(row.id, MAX_SHORT);
  const head = cleanText(row.head || row.item, MAX_TEXT);
  const issueMatch = /^[A-Za-z0-9_.-]+#([1-9][0-9]*)$/.exec(id);
  if (issueMatch) {
    const num = `#${issueMatch[1]}`;
    if (head && !head.startsWith(num)) return `${num} (${head})`;
    return head || num;
  }
  return head || id || 'Work item';
}

export function projectTimelineRow(row, entry, t0, t1) {
  if (!isObj(entry)) return null;
  const span = Math.max(1, t1 - t0);
  const segs = [];
  const points = [];
  let note = '';
  let minStartMs = Infinity;
  let maxEndMs = -Infinity;

  // Render proved backend segments only; never extrapolate spans from observation events.
  const rawSegs = Array.isArray(entry.segments) ? entry.segments : [];
  for (const seg of rawSegs) {
    if (!isObj(seg)) continue;
    const startMs = parseMs(seg.start_at);
    const endMs = parseMs(seg.end_at);
    if (!Number.isFinite(startMs) || !Number.isFinite(endMs) || endMs <= startMs || startMs > t1) continue;
    const a = Math.max(t0, startMs);
    const b = Math.min(t1, endMs);
    if (b <= a) continue;
    if (startMs < minStartMs) minStartMs = startMs;
    if (Math.min(t1, endMs) > maxEndMs) maxEndMs = Math.min(t1, endMs);
    const left = +(((a - t0) / span) * 100).toFixed(2);
    const width = Math.max(0.5, +(((b - a) / span) * 100).toFixed(2));
    segs.push({ left, width: Math.min(100 - left, width), kind: segmentClass(seg.state) });
    const segNote = cleanText(seg.blocker || seg.reason || seg.next_step, MAX_TEXT);
    if (segNote) note = segNote;
  }

  // Show valid observations and Pod merges/settlements as point markers on the same axis.
  const rawEvents = Array.isArray(entry.events) ? entry.events : [];
  for (const ev of rawEvents) {
    if (!isObj(ev)) continue;
    const atMs = parseMs(ev.at);
    if (!Number.isFinite(atMs) || atMs < t0 || atMs > t1) continue;
    const left = +(((atMs - t0) / span) * 100).toFixed(2);
    if (ev.source === 'pod' && ev.kind === 'settled') {
      points.push({ left, kind: 'delivered', pointKind: 'merge' });
    } else if (ev.kind === 'observation') {
      const kind = segmentClass(ev.state);
      points.push({ left, kind, pointKind: 'observation' });
      const evNote = cleanText(ev.blocker || ev.reason || ev.next_step, MAX_TEXT);
      if (!note && evNote) note = evNote;
    } else if (ev.kind === 'closed' || (ev.source === 'operation' && ev.kind === 'settled')) {
      points.push({ left, kind: segmentClass(ev.state || 'done'), pointKind: 'settled' });
    }
  }

  if (!segs.length && !points.length) return null;
  if (!note) note = cleanText(row.report_blocker || row.report_reason || row.blocker || row.why || row.next, MAX_TEXT);
  const durMs = segs.length && Number.isFinite(minStartMs) && Number.isFinite(maxEndMs) && maxEndMs >= minStartMs
    ? maxEndMs - minStartMs
    : NaN;
  return {
    id: cleanText(row.id, MAX_SHORT),
    repo: cleanText(row.repo, 80) || 'os',
    label: formatWorkLabel(row),
    tone: uiTone(row.st),
    word: stateWord(row.st),
    segs,
    points,
    note,
    dur: Number.isFinite(durMs) ? formatDuration(durMs) : '',
    href: safeHttpsUrl(row.url),
  };
}

// ---- Releases, Sleeping work & Usage validators ----

export function sliceCardRows(rows, showAll) {
  const list = Array.isArray(rows) ? rows : [];
  const total = list.length;
  const hasMore = total > CARD_ROW_LIMIT;
  const visible = hasMore && !showAll ? list.slice(0, CARD_ROW_LIMIT) : list;
  return { visible, total, hasMore, empty: total === 0 };
}

function formatDigestSummary(digest, current, nowMs) {
  if (!isObj(digest)) return '';
  const lastMs = parseMs(digest.last_sent_at);
  const nextMs = current ? parseMs(digest.next_at) : NaN;
  const parts = [];
  if (Number.isFinite(lastMs) && lastMs <= nowMs) parts.push(chinaWhen(lastMs, nowMs));
  if (Number.isFinite(nextMs) && nextMs > nowMs) parts.push(`next ${chinaWhen(nextMs, nowMs)}`);
  return parts.join(' · ');
}

function formatDashboardReleaseSummary(row) {
  const rowNames = isObj(row.issue_names) ? row.issue_names : null;
  const rawIssues = Array.isArray(row.issues)
    ? row.issues
    : (typeof row.issue === 'string' && row.issue.trim() ? [row.issue] : []);
  const items = [];
  let hasLabeled = false;
  for (const rawRef of rawIssues) {
    if (typeof rawRef !== 'string') continue;
    const ref = cleanText(rawRef, 160);
    if (!ref) continue;
    if (isLegacyIssueLabel(ref)) {
      items.push(ref);
      hasLabeled = true;
      continue;
    }
    if (!/^(?:pod|[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+)?#[1-9][0-9]*$/i.test(ref)) continue;
    const ceNum = /^(?:j3w1\/os|os)?(#[1-9][0-9]*)$/i.exec(ref)?.[1];
    const direct = rowNames && typeof rowNames[ref] === 'string' ? cleanText(rowNames[ref], 140) : '';
    const byNum = ceNum && rowNames && typeof rowNames[ceNum] === 'string' ? cleanText(rowNames[ceNum], 140) : '';
    const issueTitle = direct || byNum;
    const shortRef = ceNum || ref;
    if (issueTitle) {
      items.push(`${shortRef} (${issueTitle})`);
      hasLabeled = true;
    } else {
      items.push(shortRef);
    }
  }
  if (hasLabeled) return items.join(' · ');
  const title = cleanText(row.title, 140);
  if (title) {
    const missingRefs = items.filter(ref => !title.includes(ref));
    return missingRefs.length ? `${title} ${missingRefs.join(' ')}` : title;
  }
  if (items.length) return items.join(' · ');
  const summary = cleanText(row.summary, 160);
  return isLegacyIssueLabel(summary) ? summary : 'OS release';
}

function buildReleasesAndShipped(build, current, nowMs) {
  const releaseObservation = current ? build : { ...build, stale: true };
  const history = isObj(build.release_history) ? build.release_history : null;
  const validFact = f => isObj(f) && (f.state === 'verified' || f.state === 'observed') && cleanReleaseVersion(f.version)
    ? { version: cleanReleaseVersion(f.version), state: f.state }
    : null;
  const dev = validFact(history?.current?.dev);
  const edge = validFact(history?.current?.edge);

  // Fitted catalogues can retain current tool rows while dropping every OS row.
  const catalogRows = Array.isArray(build.release_rows) ? build.release_rows.filter(isObj) : [];
  const historyNotes = Array.isArray(history?.notes)
    ? history.notes.filter(n => isObj(n) && cleanReleaseVersion(n.version) && isDayKey(n.date))
    : [];
  const catalogCeRows = catalogRows.filter(r => r.product === 'OS' && cleanReleaseVersion(r.version) && isDayKey(r.date));
  const ceRows = catalogCeRows.length ? catalogCeRows : historyNotes;
  const omitted = Number.isSafeInteger(build.release_rows_omitted) && build.release_rows_omitted > 0
    ? build.release_rows_omitted : 0;
  const catalogGap = Array.isArray(build.gaps)
    && build.gaps.some(g => typeof g === 'string' && /^Release catalog:.*omitted to fit/i.test(g));
  const releasesTruncated = omitted > 0 || catalogGap;

  const ceEvidence = collectCeReleaseEvidence(releaseObservation, ceRows);
  let behind = null;
  if (dev && edge) {
    if (versionCmp(dev.version, edge.version) > 0) {
      const versions = new Set(ceEvidence.map(r => r.version)
        .filter(v => v && versionCmp(v, edge.version) > 0 && versionCmp(v, dev.version) <= 0));
      behind = versions.size || 1;
    } else {
      behind = 0;
    }
  }
  const onTrain = computeOnTrain(ceRows, releaseObservation, nowMs);

  const installedTool = product => {
    const row = catalogRows.find(r => r.product === product && r.dev === 'now');
    return row ? cleanReleaseVersion(row.version) : '';
  };

  const shipped = buildInstallSeries(releaseObservation, nowMs);

  // Count loaded OS releases only; release_rows_omitted is cross-product and must never be added to OS.
  const sortedCe = [...ceRows].sort((a, b) => versionCmp(b.version, a.version));
  const totalReleases = sortedCe.length;
  const recentReleases = sortedCe
    .slice(0, CARD_ROW_LIMIT)
    .map(r => {
      const version = cleanReleaseVersion(r.version);
      const summary = formatDashboardReleaseSummary(r);
      const atMs = parseMs(r.at);
      const when = Number.isFinite(atMs) ? chinaWhen(atMs, nowMs)
        : r.date === chinaDay(nowMs) ? 'today' : fmtShortDate.format(new Date(r.date + 'T12:00:00+08:00'));
      const isDev = dev && dev.version === version;
      const isEdge = edge && edge.version === version;
      const statusTone = isDev ? 'ok' : isEdge ? 'info' : 'neutral';
      const statusWord = isDev ? 'dev now' : isEdge ? 'edge now' : 'earlier';
      return { version, summary, when, statusTone, statusWord };
    });

  return {
    versions: {
      dev,
      edge,
      behind: behind ?? 0,
      pod: installedTool('Pod'),
      orca: installedTool('Orca'),
      digest: formatDigestSummary(build.digest, current, nowMs),
    },
    onTrain,
    shipped,
    recentReleases,
    totalReleases,
    releasesOmitted: omitted,
    releasesTruncated,
  };
}

function buildSleepingWork(build) {
  const sw = isObj(build.sleeping_work) ? build.sleeping_work : null;
  if (!sw) {
    return { unavailable: true, total: null, partial: false, rows: [], note: '' };
  }
  const note = cleanText(sw.gap, MAX_TEXT);
  if (sw.unavailable === true) {
    return { unavailable: true, total: null, partial: false, rows: [], note };
  }
  const rawRows = Array.isArray(sw.rows) ? sw.rows : [];
  const rows = [];
  for (const w of rawRows.slice(0, MAX_ROWS)) {
    if (!isObj(w)) continue;
    const repo = cleanText(w.repo, 80) || 'os';
    const branch = cleanText(w.branch || w.worktree, MAX_SHORT);
    if (!branch) continue;
    const verdict = typeof w.verdict === 'string' ? w.verdict.trim().toLowerCase() : '';
    const countsKnown = Number.isSafeInteger(w.ahead) && w.ahead >= 0 && w.ahead <= 1_000_000
      && Number.isSafeInteger(w.behind) && w.behind >= 0 && w.behind <= 1_000_000
      && verdict !== 'unknown' && verdict !== 'detached';
    const add = countsKnown ? w.ahead : 0;
    const del = countsKnown ? w.behind : 0;
    let branchState = 'unknown';
    if (verdict === 'merged') branchState = 'merged';
    else if (verdict === 'detached') branchState = 'detached';
    else if (countsKnown && ['orphan', 'stale_base', 'to_land'].includes(verdict)) branchState = 'unmerged';
    else if (countsKnown && add === 0) branchState = 'merged';
    else if (countsKnown && add > 0) branchState = 'unmerged';
    const age = cleanText(w.age, 24) || (Number.isFinite(w.age_days) && w.age_days >= 0 ? `${Math.round(w.age_days)}d` : '');
    const ageSort = Number.isFinite(w.age_days) && w.age_days >= 0 ? w.age_days : 0;
    rows.push({ repo, branch, age, ageSort, add, del, countsKnown, branchState, merged: branchState === 'merged' });
  }
  if (sw.complete === false && rows.length === 0 && (!Number.isSafeInteger(sw.total) || sw.total === 0)) {
    return { unavailable: true, total: null, partial: true, rows: [], note };
  }
  // D75: unmerged first (most ahead commits, then oldest), then unknown/detached, then merged
  const rank = s => (s === 'unmerged' ? 0 : s === 'detached' || s === 'unknown' ? 1 : 2);
  rows.sort((a, b) => rank(a.branchState) - rank(b.branchState) || b.add - a.add || b.ageSort - a.ageSort || a.branch.localeCompare(b.branch));
  const trueTotal = Number.isSafeInteger(sw.total) && sw.total >= rows.length && sw.total <= 1_000_000
    ? sw.total : rows.length;
  const partial = sw.partial === true || sw.complete === false || trueTotal > rows.length;
  return {
    unavailable: false,
    total: trueTotal,
    partial,
    rows,
    note,
  };
}

function validateSinceStrip(raw) {
  if (!isObj(raw)) return null;
  const since = cleanText(raw.since, 40);
  if (!since || !Array.isArray(raw.items)) return null;
  const items = [];
  for (const item of raw.items.slice(0, 10)) {
    if (!isObj(item)) continue;
    const key = cleanText(item.key, 40);
    const n = item.n;
    const tone = typeof item.tone === 'string' && SINCE_TONES.has(item.tone) ? item.tone : '';
    const one = cleanText(item.one, 60);
    const many = cleanText(item.many, 60) || one;
    const short = cleanText(item.short, 40) || one;
    const href = safeLocalHref(item.href);
    if (!key || !Number.isSafeInteger(n) || n <= 0 || n > 1_000_000 || !tone || !one || !href) continue;
    items.push({ key, n, tone, one, many, short, href });
  }
  return items.length ? { since, items } : null;
}

function validateSinceEvents(raw, nowMs) {
  if (!isObj(raw) || !Number.isFinite(nowMs)) return null;
  if (!Array.isArray(raw.shipped) || !Array.isArray(raw.reviews) || !Array.isArray(raw.questions)) return null;
  const parseEpochList = list => {
    const out = [];
    for (const value of list.slice(0, SINCE_EVENTS_LIMIT)) {
      if (typeof value !== 'number' || !Number.isSafeInteger(value)) return null;
      const ms = value * 1000;
      if (ms < MIN_VALID_EPOCH_MS || ms > nowMs) continue;
      out.push(ms);
    }
    return out;
  };
  const shipped = parseEpochList(raw.shipped);
  const reviews = parseEpochList(raw.reviews);
  if (shipped === null || reviews === null) return null;
  const questions = [];
  for (const item of raw.questions.slice(0, SINCE_EVENTS_LIMIT)) {
    if (!isObj(item) || typeof item.at !== 'number' || !Number.isSafeInteger(item.at)) return null;
    const ms = item.at * 1000;
    const href = safeLocalHref(item.href);
    if (!href || !(href === '/steps' || href.startsWith('/steps/') || href.startsWith('/steps#'))) return null;
    if (ms < MIN_VALID_EPOCH_MS || ms > nowMs) continue;
    questions.push({ atMs: ms, href });
  }
  return { shipped, reviews, questions };
}

function buildSinceStripFromEvents(rawEvents, lastLookedMs, nowMs) {
  if (!Number.isFinite(lastLookedMs) || lastLookedMs < MIN_VALID_EPOCH_MS || !Number.isFinite(nowMs) || lastLookedMs >= nowMs) {
    return null;
  }
  const events = validateSinceEvents(rawEvents, nowMs);
  if (!events) return null;
  const sinceLabel = chinaWhen(lastLookedMs, nowMs);
  if (!sinceLabel) return null;
  const shippedCount = events.shipped.filter(ms => ms > lastLookedMs && ms <= nowMs).length;
  const reviewsCount = events.reviews.filter(ms => ms > lastLookedMs && ms <= nowMs).length;
  const newQuestions = events.questions.filter(q => q.atMs > lastLookedMs && q.atMs <= nowMs);
  const items = [];
  if (shippedCount > 0) {
    items.push({ key: 'shipped', n: shippedCount, tone: 'ok', one: 'shipped', many: 'shipped', short: 'shipped', href: '/releases' });
  }
  if (reviewsCount > 0) {
    items.push({ key: 'reviews', n: reviewsCount, tone: 'danger', one: 'review failed', many: 'reviews failed', short: 'failed', href: '/steps#stuck' });
  }
  if (newQuestions.length > 0) {
    const href = newQuestions.length === 1 ? newQuestions[0].href : '/steps';
    items.push({ key: 'questions', n: newQuestions.length, tone: 'warn', one: 'new question', many: 'new questions', short: 'question', href });
  }
  return items.length ? validateSinceStrip({ since: sinceLabel, items }) : null;
}

function readLastLookedMs(nowMs) {
  try {
    const pairs = (globalThis.document?.cookie || '').split(';');
    const prefix = `${LAST_LOOKED_COOKIE}=`;
    for (const pair of pairs) {
      const trimmed = pair.trim();
      if (!trimmed.startsWith(prefix)) continue;
      const raw = trimmed.slice(prefix.length).trim();
      if (!/^\d{10,16}$/.test(raw)) return null;
      const ms = Number(raw);
      if (!Number.isSafeInteger(ms) || ms < MIN_VALID_EPOCH_MS || ms >= nowMs) return null;
      return ms;
    }
    return null;
  } catch {
    return null;
  }
}

function writeLastLookedMs(nowMs) {
  if (!Number.isFinite(nowMs)) return;
  const ms = Math.floor(nowMs);
  if (ms < MIN_VALID_EPOCH_MS) return;
  try {
    if (!globalThis.document) return;
    const secure = globalThis.location?.protocol === 'https:' ? '; Secure' : '';
    globalThis.document.cookie = `${LAST_LOOKED_COOKIE}=${ms}; Path=/; Max-Age=604800; SameSite=Strict${secure}`;
  } catch {
    // Cookies may be disabled in restricted browser contexts.
  }
}

function validateStageMedians(raw) {
  if (!isObj(raw)) return null;
  const byStage = {};
  let slowest = '';
  let slowestVal = 0;
  for (const stage of FLOW_STAGE_KEYS) {
    if (!Object.hasOwn(raw, stage)) continue;
    const val = raw[stage];
    if (typeof val !== 'number' || !Number.isFinite(val) || val <= 0 || val > 525_600) continue;
    const mins = Math.round(val);
    if (mins <= 0) continue;
    byStage[stage] = mins;
    if (mins > slowestVal) {
      slowestVal = mins;
      slowest = stage;
    }
  }
  return slowest ? { byStage, slowest } : null;
}

function validateSparkSeries(raw) {
  if (!Array.isArray(raw) || raw.length < 2 || raw.length > 14) return [];
  const out = [];
  for (const v of raw) {
    if (typeof v !== 'number' || !Number.isFinite(v) || v < 0 || v > 1_000_000) return [];
    out.push(v);
  }
  return out;
}

// ---- Main Dashboard Model Builder (pure, exported for unit tests) ----

export function buildDashboardModel(boardPayload, answersPayload = null, nowMs = Date.now(), options = {}) {
  const {
    authDenied = false,
    readFailed = false,
    answersFailed = false,
    answersPending = false,
    lastGoodClock = '',
    lastLookedMs = null,
  } = options;
  const hasBoard = !authDenied && isObj(boardPayload) && (isObj(boardPayload.board) || Array.isArray(boardPayload.work));

  if (!hasBoard) {
    const notice = authDenied
      ? 'Session authorization is required. Sign in again to read the Workboard.'
      : 'Workboard data is unavailable. Waiting for the next read.';
    return {
      unavailable: true,
      authDenied,
      readFailed: true,
      current: false,
      actionsDisarmed: true,
      hasAgents: false,
      workingAgents: 0,
      nowMs,
      nowClock: chinaClock(nowMs),
      staleNotice: notice,
      since: null,
      inbox: { cards: [], posts: [] },
      versions: { dev: null, edge: null, behind: 0, pod: '', orca: '', digest: '', sleepingCount: null },
      kpis: null,
      waiting: {
        items: [],
        undelivered: [],
        telegram: '',
        telegramUntilMs: null,
        notice,
        complete: false,
        recentAnswers: {
          rows: [],
          total: 0,
          notice: authDenied ? 'Session authorization required.' : 'Recent answers unavailable.',
          proofs: new Set(),
          coverage: 'unavailable',
          authorized: false,
        },
      },
      flow: null,
      look: null,
      queueHolds: { paused: [], queued: [], partial: false, omitted: 0 },
      podWaits: { status: 'unavailable', items: [], omitted: 0 },
      timeline: { rows: [], ticks: [], nowLabel: `${chinaClock(nowMs)} now` },
      shipped: { days: [], total14: 0, lowerBound: false, today: 0, todayKnown: false, todayLowerBound: false, bestDay: 0, busiestIndex: -1 },
      sleeping: { unavailable: true, total: null, partial: false, rows: [], note: '' },
      releases: { rows: [], total: 0, omitted: 0, truncated: false },
      weeklyDelivery: { available: false, currentWeek: '', weeks: [], notice: 'Weekly delivery counters unavailable.' },
      unknownCount: 0,
    };
  }

  const board = isObj(boardPayload.board) ? boardPayload.board : boardPayload;
  const build = Array.isArray(board.build) && isObj(board.build[0]) ? board.build[0] : isObj(board.build) ? board.build : {};
  const snapshotFresh = (boardPayload.snapshot === undefined || boardPayload.snapshot === 'fresh') && build.stale !== true;
  const current = snapshotFresh && !readFailed;
  const actionsDisarmed = !current || answersPending;

  const rawWorkAll = Array.isArray(board.work) ? board.work.filter(isObj) : [];
  let workOmitted = 0;
  let workPartial = false;
  const workGapLines = [];
  if (Array.isArray(build.gaps)) {
    for (const g of build.gaps) {
      if (typeof g === 'string' && g.trim()) workGapLines.push(g);
    }
  }
  for (const raw of rawWorkAll) {
    const rawId = typeof raw.id === 'string' ? raw.id.trim() : '';
    if (/^page-gap:/.test(rawId)) {
      const itemText = typeof raw.item === 'string' ? raw.item.trim() : '';
      if (itemText) workGapLines.push(itemText);
      if (!itemText || /\bwork\b/i.test(itemText)) workPartial = true;
    }
  }
  // These fits discard different rows. A page-gap row can repeat the same notice.
  const workOmittedByFit = new Map();
  for (const line of workGapLines) {
    const m = WORK_OMISSION_RE.exec(line);
    if (m) {
      workPartial = true;
      const [, fit, digits] = m;
      const count = Number(digits);
      if (Number.isSafeInteger(count)) {
        workOmittedByFit.set(fit, Math.max(workOmittedByFit.get(fit) ?? 0, count));
      }
    }
  }
  for (const count of workOmittedByFit.values()) workOmitted += count;
  const nonGapWork = rawWorkAll.filter(r => !/^(page-)?gap:/.test(typeof r.id === 'string' ? r.id.trim() : ''));
  if (nonGapWork.length > MAX_ROWS) {
    workPartial = true;
    workOmitted += nonGapWork.length - MAX_ROWS;
  }
  const workReadIncomplete = workPartial || workGapLines.some(line => WORK_READ_GAP_RE.test(line));

  const rawWork = nonGapWork.slice(0, MAX_ROWS);
  const rawAgents = Array.isArray(board.agents) ? board.agents.filter(isObj).slice(0, MAX_ROWS) : [];
  const rawSteps = Array.isArray(board.steps) ? board.steps.filter(isObj).slice(0, MAX_ROWS) : [];
  const timelineWork = isObj(build.timeline?.work) ? build.timeline.work : {};

  const rows = rawWork.map(raw => {
    const id = cleanText(raw.id, MAX_SHORT);
    const st = workState(raw);
    const stageStr = typeof raw.stage === 'string' ? raw.stage : '';
    const lane = /^(page-)?gap:/.test(id) ? '' : (STAGE_LANES.get(stageStr) || '');
    const parked = raw.work_state === 'parked' && /^role:[^/]+\/lead$/.test(id);
    return {
      ...raw,
      id,
      st,
      lane,
      parked,
      closedMs: parseMs(raw.closed_at),
      reportMs: parseMs(raw.report_at),
    };
  });
  const knownWorkIds = new Set(rows.map(r => r.id).filter(Boolean));
  const nowSec = Math.floor(nowMs / 1000);

  // Validated owner cards with real expiry & telegram_until enforcement
  const cards = validateOwnerCards(build.needs_you, snapshotFresh, nowSec, knownWorkIds, build.telegram_until);
  const recentAnswers = answersPending
    ? { rows: [], total: 0, notice: 'Reauthorizing…', proofs: new Set(), coverage: 'unavailable', authorized: false }
    : validateRecentAnswers(answersPayload, nowMs);
  if (!answersPending && answersFailed && !recentAnswers.notice) {
    recentAnswers.notice = recentAnswers.rows.length
      ? 'Recent answers refresh failed; showing the last read.'
      : 'Recent answers unavailable.';
  }
  cards.cards = cards.cards.filter(card => !card.proof || !recentAnswers.proofs.has(card.proof));
  const linkedCardWorkIds = new Set(cards.cards.map(c => c.workId).filter(Boolean));

  // Validated open ready owner steps (full Board producer always carries validated parts 1..10)
  const openSteps = [];
  for (const step of rawSteps) {
    if (step.status !== 'open') continue;
    const id = cleanText(step.id, 64);
    const title = cleanText(step.title, MAX_TEXT);
    if (!id || !STEP_ID_RE.test(id) || !title) continue;
    if (typeof step.blocker === 'string' && step.blocker.trim() !== '') continue;
    const parts = validateTypedParts(step.parts, { required: true });
    if (parts === null) continue;
    const createdMs = typeof step.created === 'string' && STEP_TIMESTAMP_RE.test(step.created) ? parseMs(step.created) : NaN;
    openSteps.push({
      id,
      title,
      from: cleanText(step.from, MAX_SHORT),
      createdMs,
      parts,
    });
  }
  openSteps.sort((a, b) => (a.createdMs || Infinity) - (b.createdMs || Infinity));

  // Work items waiting on j3w1 (not already linked to an open card)
  const waitingRows = rows
    .filter(r => r.st === 'you' && r.lane === 'now' && !r.parked && !linkedCardWorkIds.has(r.id))
    .map(r => ({
      id: r.id,
      repo: cleanText(r.repo, 80) || 'os',
      title: formatWorkLabel(r),
      meta: cleanText(r.next || r.report_reason || r.why, MAX_TEXT) || 'Waiting on j3w1',
      openedAtMs: Number.isFinite(r.reportMs) ? r.reportMs : NaN,
      href: safeHttpsUrl(r.url),
    }));

  // Combined waiting list (open items only, oldest first)
  const waitingItems = [
    ...cards.cards.map(c => ({ kind: 'card', sortMs: c.openedAtMs, data: c })),
    ...openSteps.map(s => ({ kind: 'step', sortMs: Number.isFinite(s.createdMs) ? s.createdMs : Infinity, data: s })),
    ...waitingRows.map(w => ({ kind: 'work', sortMs: Number.isFinite(w.openedAtMs) ? w.openedAtMs : Infinity, data: w })),
  ].sort((a, b) => a.sortMs - b.sortMs);

  if (waitingItems.length === 0) {
    const settled = rawSteps.filter(step => ['done', 'dropped'].includes(step.status)).map(step => {
      const sortMs = parseMs(step._updated);
      return {
        title: cleanText(step.title, MAX_TEXT) || 'Owner step',
        time: Number.isFinite(sortMs) ? chinaWhen(sortMs, nowMs) : '',
        sortMs: Number.isFinite(sortMs) ? sortMs : 0,
        delivery: step.status === 'done' ? 'Settled' : 'Dropped',
        answer: '',
      };
    });
    recentAnswers.rows = [...recentAnswers.rows, ...settled]
      .sort((left, right) => right.sortMs - left.sortMs).slice(0, RECENT_ANSWERS_LIMIT);
    recentAnswers.total += settled.length;
  }

  const projectedInboxCards = waitingItems.map(entry => {
    if (entry.kind === 'card') {
      const c = entry.data;
      const age = formatDuration(Math.max(0, nowMs - c.openedAtMs)) || chinaWhen(c.openedAtMs, nowMs);
      const note = c.expiresAtMs ? `expires ${chinaWhen(c.expiresAtMs, nowMs)}` : '';
      return {
        ...(c.slug ? { key: `card:${c.slug}` } : {}),
        kind: c.isSignin ? 'GitHub sign-in' : 'Telegram card',
        icon: c.isSignin ? 'github' : 'send',
        brand: c.isSignin ? 'github' : 'telegram',
        plan: c.isSignin ? (c.meta || 'Passwords') : (c.from || 'OS'),
        title: c.title,
        age,
        href: c.isSignin ? c.href : (c.slug ? `/steps/${c.slug}` : '/steps'),
        ...(note ? { note } : {}),
      };
    }
    if (entry.kind === 'step') {
      const s = entry.data;
      return {
        kind: 'Owner step',
        icon: 'steps',
        plan: s.from || 'OS',
        title: s.title,
        age: Number.isFinite(s.createdMs) ? formatDuration(Math.max(0, nowMs - s.createdMs)) : '',
        href: `/steps/${encodeURIComponent(s.id)}`,
      };
    }
    const w = entry.data;
    return {
      kind: 'Waiting on j3w1',
      icon: 'steps',
      plan: w.repo || 'os',
      title: w.title,
      age: Number.isFinite(w.openedAtMs) ? formatDuration(Math.max(0, nowMs - w.openedAtMs)) : '',
      href: w.id ? `/#row=${encodeURIComponent(w.id)}` : '/',
    };
  });
  const inboxPosts = snapshotFresh
    ? validateInboxPosts(build.needs_you?.posts, Math.max(0, 300 - projectedInboxCards.length))
    : [];
  const inboxTotal = projectedInboxCards.length + inboxPosts.length;
  const inbox = {
    cards: projectedInboxCards, posts: inboxPosts,
    coverage: cards.coverage,
    notice: cards.notice,
    emptyUncertain: workReadIncomplete && inboxTotal === 0,
  };
  const oldestInboxMs = waitingItems.find(entry => Number.isFinite(entry.sortMs))?.sortMs;
  const oldestAge = Number.isFinite(oldestInboxMs) ? formatDuration(Math.max(0, nowMs - oldestInboxMs)) : '';
  const since = validateSinceStrip(build.since)
    || (snapshotFresh ? buildSinceStripFromEvents(build.since_events, lastLookedMs, nowMs) : null);
  const stageMedians = snapshotFresh ? validateStageMedians(build.stage_medians_7d) : null;
  const kpiSparks = snapshotFresh && isObj(build.kpi_sparks) ? build.kpi_sparks : {};
  const podWaits = validatePodWaits(build.pod_waits, current, nowMs);

  // Timeline (today, China time: proved segments + valid observation/merge points, accurate tick offsets)
  const dayStartMs = chinaDayStart(nowMs);
  const morningMs = dayStartMs + 8 * 3600_000;
  const t0 = nowMs - morningMs >= 2 * 3600_000 ? morningMs : dayStartMs;
  const t1 = Math.max(t0 + 60_000, nowMs);
  const timelineSpan = Math.max(60_000, t1 - t0);
  const timelineRows = [];
  for (const r of rows) {
    if ((r.lane !== 'now' && r.lane !== 'done') || r.parked) continue;
    const entry = Object.hasOwn(timelineWork, r.id) ? timelineWork[r.id] : null;
    if (!entry) continue;
    const projected = projectTimelineRow(r, entry, t0, t1);
    if (projected) timelineRows.push(projected);
  }
  const axisTicks = [];
  for (let t = t0; t < t1; t += 2 * 3600_000) {
    const left = +(((t - t0) / timelineSpan) * 100).toFixed(2);
    if (left === 0 || left <= 78) {
      axisTicks.push({ label: chinaClock(t), left });
    }
  }

  // Queue and holds (single source of truth, D49 single bucket per item)
  // Compute selectable rendered Dashboard row IDs first so queue dependencies only link to genuinely selectable targets.
  const byId = new Map(rows.map(row => [row.id, row]));
  const pausedRaw = [];
  const pausedIds = new Set();
  for (const r of rows) {
    if (!r.id || r.st === 'notice' || r.st === 'rejected' || r.st === 'unknown') continue;
    const isHeld = (r.lane === 'now' && (r.st === 'paused' || r.parked))
      || (snapshotFresh && r.pod_hold === true && (r.lane === 'now' || r.lane === 'paused'));
    if (!isHeld || pausedIds.has(r.id)) continue;
    pausedIds.add(r.id);
    pausedRaw.push(r);
  }
  // Unobserved status Unknown in stage next is NOT queued.
  const queuedRaw = rows.filter(r => r.lane === 'next' && r.st === 'queued' && !pausedIds.has(r.id));
  const selectableDashboardIds = new Set([
    ...cards.cards.map(c => c.workId).filter(Boolean),
    ...openSteps.map(s => `owner:${s.id}`),
    ...waitingRows.map(w => w.id).filter(Boolean),
    ...pausedRaw.map(r => r.id).filter(Boolean),
    ...queuedRaw.map(r => r.id).filter(Boolean),
    ...timelineRows.map(r => r.id).filter(Boolean),
  ]);
  const paused = pausedRaw.map(r => ({
    id: r.id,
    work: formatWorkLabel(r),
    holder: cleanText(r.holder || r.who, MAX_SHORT) || 'Unassigned',
    since: Number.isFinite(r.reportMs) ? chinaWhen(r.reportMs, nowMs) : cleanText(r.report_short || r.changed_short, 40),
    ...queueReason(r, byId, selectableDashboardIds, 'On hold'),
  }));
  const queued = queuedRaw.map(r => ({
    id: r.id,
    work: formatWorkLabel(r),
    holder: cleanText(r.holder || r.who, MAX_SHORT) || 'Unassigned',
    since: Number.isFinite(r.reportMs) ? chinaWhen(r.reportMs, nowMs) : cleanText(r.changed_short || r.opened_short, 40),
    ...queueReason(r, byId, selectableDashboardIds, 'Queued'),
  }));

  // Single-bucket active & stage counts (proved holds excluded from blocked/activeNow per D49)
  const unknownCount = rows.filter(r => r.st === 'unknown' && !pausedIds.has(r.id) && r.lane !== '').length;
  const activeNow = rows.filter(r =>
    r.lane === 'now' && !r.parked && !pausedIds.has(r.id)
    && r.st !== 'notice' && r.st !== 'rejected' && r.st !== 'unknown'
  );
  const countState = s => activeNow.filter(r => r.st === s).length;
  const workingCount = countState('working');
  const reviewCount = countState('review');
  const deliveredCount = countState('delivered');
  const blockedCount = countState('blocked');
  const failedCount = countState('failed');
  const silentCount = countState('silent');
  const openCount = rows.filter(r => r.lane === 'open' && r.st !== 'unknown' && !pausedIds.has(r.id)).length;
  const weekCutoff = chinaDayStart(nowMs) - 6 * DAY_MS;
  const closed7d = rows.filter(r => r.lane === 'done' && Number.isFinite(r.closedMs) && r.closedMs >= weekCutoff).length;

  const movingTotal = workingCount;
  const lookTotal = blockedCount + failedCount + silentCount + paused.length;
  const flowTotal = openCount + queued.length + workingCount + reviewCount + deliveredCount + closed7d;
  const firstAttention = activeNow.find(r => r.st === 'failed')
    || activeNow.find(r => r.st === 'blocked')
    || activeNow.find(r => r.st === 'silent')
    || null;
  const attentionNote = firstAttention
    ? {
      tone: firstAttention.st === 'silent' ? 'warn' : 'danger',
      work: formatWorkLabel(firstAttention),
      detail: cleanText(firstAttention.report_blocker || firstAttention.report_reason || firstAttention.blocker || firstAttention.next, MAX_TEXT),
    }
    : null;

  // Releases, Shipped per day (D93/D94), Sleeping work (D40, D75, D77)
  const {
    versions, onTrain, shipped, recentReleases, totalReleases, releasesOmitted, releasesTruncated,
  } = buildReleasesAndShipped(build, current, nowMs);
  const sleeping = buildSleepingWork(build);
  const weeklyDelivery = buildWeeklyDelivery(build);
  versions.sleepingCount = sleeping.unavailable ? null : sleeping.total;
  versions.sleepingPartial = sleeping.partial;

  const {
    days: shipped14, total14, lowerBound, today: todayShippedCount, todayKnown, todayLowerBound, bestDay,
  } = shipped;
  const knownDays = shipped14.filter(day => day.dev !== null).length;

  // Agents & real served tab counts
  const hasAgents = Array.isArray(board.agents);
  const workingAgents = countWorkingAgents(rawAgents);
  let staleNotice = '';
  if (readFailed) {
    staleNotice = `Refresh failed. Showing the last read${lastGoodClock ? ` from ${lastGoodClock}` : ''}; actions are paused until a fresh read succeeds.`;
  } else if (!snapshotFresh) {
    staleNotice = 'Showing a stale Workboard snapshot; actions are paused until a fresh read arrives.';
  }

  return {
    unavailable: false,
    authDenied: false,
    readFailed,
    current,
    actionsDisarmed,
    hasAgents,
    workingAgents,
    nowMs,
    nowClock: chinaClock(nowMs),
    releaseQueue: board.release_queue,
    staleNotice,
    priorityQueue: board.priority_queue,
    since,
    inbox,
    unknownCount,
    versions,
    kpis: {
      needsYou: {
        total: inboxTotal,
        cards: cards.cards.length,
        steps: openSteps.length,
        items: waitingRows.length,
        posts: inboxPosts.length,
        hasWarn: projectedInboxCards.length > 0,
        oldestAge,
        complete: cards.complete,
        spark: validateSparkSeries(kpiSparks.needs_you),
      },
      moving: {
        total: movingTotal,
        inReview: reviewCount,
        queued: queued.length,
        delivered: deliveredCount,
        partial: workPartial,
        spark: validateSparkSeries(kpiSparks.moving),
      },
      needsLook: {
        total: lookTotal,
        failed: failedCount,
        paused: paused.length,
        blocked: blockedCount,
        silent: silentCount,
        partial: workPartial,
        spark: validateSparkSeries(kpiSparks.needs_look),
      },
      shippedToday: {
        total: todayKnown ? todayShippedCount : null,
        todayLowerBound: Boolean(todayLowerBound),
        total14: knownDays > 0 ? total14 : null,
        total14LowerBound: Boolean(lowerBound),
        knownDays,
        todayKnown,
        onTrain: onTrain.known ? onTrain.count : null,
        onTrainExact: Boolean(onTrain.exact),
        onTrainText: onTrain.kpiText || (onTrain.known ? `${onTrain.count}${onTrain.exact ? '' : '+'} awaiting publication` : 'publication status unavailable'),
        spark: shipped14.slice(-7).map(d => d.total ?? 0),
        sparkMax: Math.max(1, bestDay),
      },
    },
    waiting: {
      items: waitingItems,
      undelivered: cards.failed,
      telegram: cards.telegram,
      telegramUntilMs: cards.telegramUntilMs,
      notice: cards.notice,
      complete: cards.complete,
      workReadIncomplete,
      recentAnswers,
    },
    flow: {
      total: flowTotal,
      open: openCount,
      queued: queued.length,
      working: workingCount,
      review: reviewCount,
      delivered: deliveredCount,
      closed7d,
      unknown: unknownCount,
      partial: workPartial,
      omitted: workOmitted,
      stageMedians,
    },
    look: {
      total: lookTotal,
      blocked: blockedCount,
      failed: failedCount,
      silent: silentCount,
      paused: paused.length,
      note: attentionNote,
      partial: workPartial,
      omitted: workOmitted,
    },
    queueHolds: { paused, queued, partial: workPartial, omitted: workOmitted },
    podWaits,
    timeline: {
      rows: timelineRows,
      ticks: axisTicks,
      nowLabel: `${chinaClock(t1)} now`,
    },
    shipped,
    sleeping,
    releases: {
      rows: recentReleases,
      total: totalReleases,
      omitted: releasesOmitted,
      truncated: releasesTruncated,
    },
    weeklyDelivery,
  };
}

function buildWeeklyDelivery(build) {
  const raw = isObj(build.weekly_delivery) ? build.weekly_delivery : null;
  if (!raw || raw.schema !== 'ce-weekly-delivery/v1' || !Array.isArray(raw.weeks)) {
    return { available: false, currentWeek: '', weeks: [], notice: 'Weekly delivery counters unavailable.' };
  }
  const weeks = [];
  for (const row of raw.weeks.slice(0, 4)) {
    if (!isObj(row)) continue;
    const week = cleanText(row.week, 24);
    if (!week) continue;
    const coverage = cleanText(row.coverage, 24) || 'not_measured';
    const summary = cleanText(row.summary, MAX_TEXT) || `${week}: not measured`;
    const tone = coverage === 'complete' ? 'ok' : (coverage === 'gap' || coverage === 'unavailable' ? 'warn' : 'neutral');
    const coverageLabel = coverage === 'complete'
      ? 'complete'
      : coverage === 'gap'
        ? 'gaps · not measured'
        : coverage === 'partial'
          ? 'partial · not measured'
          : 'not measured';
    weeks.push({
      week,
      coverage,
      coverageLabel,
      tone,
      summary,
      neverStarted: typeof row.never_started === 'number' && Number.isFinite(row.never_started) ? row.never_started : null,
      emptyEpisodes: typeof row.empty_episodes === 'number' && Number.isFinite(row.empty_episodes) ? row.empty_episodes : null,
      emptySeconds: typeof row.empty_seconds === 'number' && Number.isFinite(row.empty_seconds) ? row.empty_seconds : null,
      idleEpisodes: typeof row.idle_episodes === 'number' && Number.isFinite(row.idle_episodes) ? row.idle_episodes : null,
      unreadyEpisodes: typeof row.unready_episodes === 'number' && Number.isFinite(row.unready_episodes) ? row.unready_episodes : null,
    });
  }
  return {
    available: weeks.length > 0,
    currentWeek: cleanText(raw.current_week, 24),
    weeks,
    notice: weeks.length > 0 ? '' : 'Weekly delivery counters not measured.',
  };
}

// ---- Renderers (pure markup builders using CEUI) ----

function renderVersionRow(versions, popOpen) {
  const C = ui();
  const sleepingText = versions.sleepingCount === null
    ? 'unavailable'
    : `${plural(versions.sleepingCount, 'worktree')}${versions.sleepingPartial ? ' (partial)' : ''}`;
  const extraChips = [
    versions.pod && `<span class="ver-chip"><i>Pod</i><b>${C.esc(versions.pod)}</b></span>`,
    versions.orca && `<span class="ver-chip"><i>Orca</i><b>${C.esc(versions.orca)}</b></span>`,
    `<span class="ver-chip info"><i>sleeping</i><b>${C.esc(sleepingText)}</b></span>`,
    versions.digest && `<span class="ver-chip"><i>digest</i><b>${C.esc(versions.digest)}</b></span>`,
  ].filter(Boolean);
  const rest = extraChips.join('');
  const devChip = versions.dev
    ? `<span class="ver-chip ${versions.dev.state === 'verified' ? 'ok' : ''}"><i>dev</i><b>${C.esc(versions.dev.version)}</b>${versions.dev.state === 'verified' ? C.sg('ok') : C.sg('neutral')}</span>`
    : `<span class="ver-chip"><i>dev</i><b>—</b></span>`;
  const behindHtml = versions.behind > 0 ? `<span class="vs">${C.sg('warn')}${C.esc(String(versions.behind))} behind</span>` : '';
  const popBtn = extraChips.length
    ? `<span class="ver-anchor" data-pop-anchor><button type="button" class="ver-chip-btn" data-ver-toggle data-focus-id="ver-toggle" aria-expanded="${popOpen ? 'true' : 'false'}" aria-haspopup="dialog" aria-controls="dash-ver-pop" aria-label="${C.esc(`Show ${extraChips.length} more versions`)}">${C.ic('down', 'ic-xs')}</button><div class="ver-pop" id="dash-ver-pop" data-ver-pop data-pop role="dialog" aria-label="${C.esc(`${extraChips.length} more versions`)}"${popOpen ? '' : ' hidden'}>${rest}</div></span>`
    : '';
  const edgeChip = versions.edge
    ? `<span class="ver-chip ${versions.behind > 0 ? 'warn' : 'ok'}"><i>edge</i><b>${C.esc(versions.edge.version)}</b>${behindHtml}${popBtn}</span>`
    : `<span class="ver-chip"><i>edge</i><b>—</b>${popBtn}</span>`;
  return `<div class="ver-row" aria-label="Versions">${devChip}${edgeChip}${rest ? `<span class="ver-more">${rest}</span>` : ''}</div>`;
}

function renderSinceStrip(since) {
  if (!since || !since.items.length) return '';
  const C = ui();
  return `<nav class="since" data-since aria-label="${C.esc(`Since you last looked, at ${since.since}`)}"><span class="since-l">${C.ic('clock', 'ic-xs')}<span><span class="l-long">since </span>${C.esc(since.since)}</span></span>${since.items.map(i => {
    const label = i.n === 1 ? i.one : i.many;
    return `<a class="since-i" href="${C.url(i.href)}" data-since-item="${C.esc(i.key)}" aria-label="${C.esc(`${i.n} ${label} since ${since.since}`)}">${C.sg(i.tone)}<b>${i.n}</b><span class="l-long">${C.esc(label)}</span><span class="l-short">${C.esc(i.short)}</span></a>`;
  }).join('')}</nav>`;
}

function renderSpark(values, maxOverride = null) {
  if (!Array.isArray(values) || !values.length) return '';
  const max = Number.isFinite(maxOverride) && maxOverride > 0 ? maxOverride : Math.max(1, ...values);
  return `<span class="spark" aria-hidden="true">${values.map((v, i) => {
    const h = Math.max(6, Math.round((v / max) * 100));
    const dim = i === values.length - 1 ? '' : ' class="dim"';
    return `<i${dim} style="height:${h}%"></i>`;
  }).join('')}</span>`;
}

function renderKpiStrip(model) {
  const C = ui();
  if (model.unavailable || !model.kpis) {
    const tone = model.authDenied ? 'danger' : 'warn';
    const sub = model.authDenied ? 'authorization required' : 'read unavailable';
    return `<section class="kpi-strip" aria-label="Key figures" data-kpi-unavailable="1">
      <div class="kpi-card">
        <div class="kpi-top"><span class="kpi-label">Needs you</span></div>
        <div class="kpi-val" data-needs-you="unavailable">${C.sg(tone)}<span>—</span></div>
        <div class="kpi-sub">${C.esc(sub)}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-top"><span class="kpi-label">${C.sg('neutral')}<span>Moving</span></span></div>
        <div class="kpi-val"><span>—</span></div>
        <div class="kpi-sub">${C.esc(sub)}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-top"><span class="kpi-label">${C.sg(tone)}<span>Needs a look</span></span></div>
        <div class="kpi-val"><span>—</span></div>
        <div class="kpi-sub">${C.esc(sub)}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-top"><span class="kpi-label">${C.sg('neutral')}<span>Shipped today</span></span></div>
        <div class="kpi-val"><span>—</span></div>
        <div class="kpi-sub">${C.esc(sub)}</div>
      </div>
    </section>`;
  }

  const ny = model.kpis.needsYou;
  const nyWaiting = ny.total - (ny.posts || 0);
  const nyParts = (ny.posts > 0
    ? [
      nyWaiting && plural(nyWaiting, 'card'),
      plural(ny.posts, 'post'),
    ]
    : [
      ny.cards && plural(ny.cards, 'card'),
      ny.steps && plural(ny.steps, 'step'),
      ny.items && plural(ny.items, 'item'),
    ]).filter(Boolean).join(' · ');
  const nyUncertain = model.inbox.emptyUncertain;
  const nyCount = nyUncertain ? '—' : model.inbox.coverage === 'partial' ? `${ny.total}+` : ny.total;
  const defaultNySub = nyUncertain ? 'Needs you count unknown' : ny.total === 0
    ? (ny.complete ? 'Nothing waits on you' : 'No open item in this read')
    : nyWaiting > 0
      ? (ny.oldestAge ? `oldest ${ny.oldestAge}` : 'oldest first')
      : 'no card is open';
  const nySub = model.inbox.notice || defaultNySub;
  const nyGlyph = ny.hasWarn ? C.sg('warn') : (ny.complete && !nyUncertain ? C.sg('ok') : C.sg('neutral'));

  const mv = model.kpis.moving;
  const mvPlus = mv.partial ? '+' : '';
  const lk = model.kpis.needsLook;
  const lkPlus = lk.partial ? '+' : '';
  const lkGlyph = lk.total > 0 ? C.sg('danger') : (lk.partial ? C.sg('neutral') : C.sg('ok'));
  const sh = model.kpis.shippedToday;

  return `<section class="kpi-strip" aria-label="Key figures">
    <div class="kpi-card">
      <div class="kpi-top"><span class="kpi-label">Needs you</span>${renderSpark(ny.spark)}</div>
      <div class="kpi-val" data-needs-you="${nyCount}">${nyGlyph}<span>${nyCount}</span>${nyParts ? `<small>${C.esc(nyParts)}</small>` : ''}</div>
      <div class="kpi-sub">${C.esc(nySub)}</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-top"><span class="kpi-label">${C.sg('working')}<span>Moving</span></span>${renderSpark(mv.spark)}</div>
      <div class="kpi-val"><span>${mv.total}${mvPlus}</span><small>${C.esc(`${mv.inReview}${mvPlus} in review`)}</small></div>
      <div class="kpi-sub">${C.esc(`${mv.queued}${mvPlus} queued · ${mv.delivered}${mvPlus} delivered`)}</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-top"><span class="kpi-label">${lkGlyph}<span>Needs a look</span></span>${renderSpark(lk.spark)}</div>
      <div class="kpi-val"><span>${lk.total}${lkPlus}</span><small>${C.esc(`${lk.failed}${lkPlus} failed · ${lk.paused}${lkPlus} paused`)}</small></div>
      <div class="kpi-sub">${C.esc(`${lk.blocked}${lkPlus} blocked · ${lk.silent}${lkPlus} silent`)}</div>
    </div>
    <a class="kpi-card" href="/releases?today=1" data-kpi-shipped-today data-focus-id="kpi-shipped-today">
      <div class="kpi-top"><span class="kpi-label">${C.sg('ok')}<span>Shipped today</span></span>${renderSpark(sh.spark, sh.sparkMax)}</div>
      <div class="kpi-val"><span>${sh.total === null ? '—' : `${sh.total}${sh.todayLowerBound ? '+' : ''}`}</span><small>${C.esc(sh.total14 === null ? 'no release data' : `${sh.total14LowerBound ? 'at least ' : ''}${sh.total14} in 14 days`)}</small></div>
      <div class="kpi-sub">${C.esc(sh.onTrainText || (sh.onTrain === null ? 'publication status unavailable' : `${sh.onTrain} awaiting publication`))}</div>
    </a>
  </section>`;
}

function renderWaitingCard(entry, index, waiting, nowMs, disarmed) {
  const C = ui();
  const isOldest = index === 0 && waiting.items.length > 1;
  if (entry.kind === 'card') {
    const c = entry.data;
    const focusPrefix = stableFocusKey('card', c.proof ? c.proof.slice(0, 16) : (c.workId || String(c.openedAtMs)));
    const rowAttr = c.workId ? ` data-dashboard-row="${C.esc(c.workId)}" data-focus-id="${C.esc(focusPrefix)}" tabindex="-1"` : '';
    const expiresAttr = c.expiresAtMs ? ` data-card-expires="${c.expiresAtMs}"` : '';
    const time = chinaWhen(c.openedAtMs, nowMs);
    if (c.isSignin) {
      const meta = c.meta || 'Passwords';
      const action = disarmed || !c.href
        ? `<button type="button" class="brand-btn" data-identity="github" data-focus-id="${C.esc(focusPrefix)}:github" disabled aria-disabled="true">${C.ic('github', 'ic-sm')}<span>Open GitHub sign-in</span></button>`
        : `<a class="brand-btn" data-identity="github" data-focus-id="${C.esc(focusPrefix)}:github" href="${C.url(c.href)}">${C.ic('github', 'ic-sm')}<span>Open GitHub sign-in</span></a>`;
      return `<article class="wait-card" data-wait-kind="signin"${rowAttr}${expiresAttr}>
        <div class="wait-card-top">${C.kindInline('github', 'GitHub sign-in', 'github')}<span>${C.esc(time)}${isOldest ? ' · oldest' : ''}</span></div>
        <div class="wait-card-title">${C.iss(c.title)}</div>
        <div class="wait-card-meta">${C.esc(meta)}</div>
        ${action}
      </article>`;
    }
    const metaBits = [
      c.from && `Asked by ${c.from}`,
      c.expiresAtMs && `expires ${chinaWhen(c.expiresAtMs, nowMs)}`,
    ].filter(Boolean).join(' · ');
    const partsHtml = c.parts.length
      ? `<div class="part-list wait-card-parts">${stepParts(c.parts, { focusPrefix, disarmed })}</div>`
      : '';
    const optsHtml = c.options.length
      ? `<div class="wait-card-opts"><span>Options:</span>${c.options.map(o => `<span class="wait-card-opt">${C.esc(o)}</span>`).join('')}</div>`
      : '';
    let action = `<span class="wait-card-note">Answer this card in Telegram.</span>`;
    if (waiting.telegram) {
      action = disarmed
        ? `<button type="button" class="brand-btn" data-identity="telegram" data-focus-id="${C.esc(focusPrefix)}:telegram" disabled aria-disabled="true">${C.ic('send', 'ic-sm')}<span>Answer in Telegram</span></button>`
        : `<a class="brand-btn" data-identity="telegram" data-focus-id="${C.esc(focusPrefix)}:telegram"${expiresAttr} href="${C.url(waiting.telegram)}" target="_blank" rel="noopener noreferrer">${C.ic('send', 'ic-sm')}<span>Answer in Telegram</span></a>`;
    }
    return `<article class="wait-card" data-wait-kind="card"${rowAttr}${expiresAttr}>
      <div class="wait-card-top">${C.kindInline('send', 'Telegram card', 'telegram')}<span>${C.esc(time)}${isOldest ? ' · oldest' : ''}</span></div>
      <div class="wait-card-title">${C.iss(c.title)}</div>
      ${metaBits ? `<div class="wait-card-meta">${C.rmR(C.raw(C.esc(metaBits)))}</div>` : ''}
      ${partsHtml}${optsHtml}${action}
    </article>`;
  }
  if (entry.kind === 'step') {
    const s = entry.data;
    const focusPrefix = stableFocusKey('step', s.id);
    const time = Number.isFinite(s.createdMs) ? chinaWhen(s.createdMs, nowMs) : '';
    const partSummary = summarizeParts(s.parts);
    const metaBits = [formatAskedBy(s.from), partSummary].filter(Boolean).join(' · ');
    const partsHtml = s.parts.length
      ? `<div class="part-list wait-card-parts">${stepParts(s.parts, { focusPrefix, disarmed })}</div>`
      : '';
    return `<article class="wait-card" data-wait-kind="step" data-dashboard-row="owner:${C.esc(s.id)}" data-focus-id="${C.esc(focusPrefix)}" tabindex="-1">
      <div class="wait-card-top">${C.kindInline('steps', 'Owner step')}<span>${C.esc(time)}${isOldest ? ' · oldest' : ''}</span></div>
      <div class="wait-card-title">${C.iss(s.title)}</div>
      ${metaBits ? `<div class="wait-card-meta">${C.rmR(C.raw(C.esc(metaBits)))}</div>` : ''}
      ${partsHtml}
      <a class="wait-act" data-focus-id="${C.esc(focusPrefix)}:open" href="${C.url('/steps/' + encodeURIComponent(s.id))}">${C.ic('steps', 'ic-sm')}<span>Open step</span></a>
    </article>`;
  }
  const w = entry.data;
  const focusPrefix = stableFocusKey('work', w.id);
  const rowAttr = w.id ? ` data-dashboard-row="${C.esc(w.id)}" data-focus-id="${C.esc(focusPrefix)}" tabindex="-1"` : '';
  const time = Number.isFinite(w.openedAtMs) ? chinaWhen(w.openedAtMs, nowMs) : '';
  const openBtn = w.href
    ? `<a class="wait-act" data-focus-id="${C.esc(focusPrefix)}:open" href="${C.url(w.href)}" target="_blank" rel="noopener noreferrer">${C.ic('ext', 'ic-sm')}<span>Open item</span></a>`
    : '';
  return `<article class="wait-card" data-wait-kind="work"${rowAttr}>
    <div class="wait-card-top">${C.kindInline('steps', 'Waiting on j3w1')}<span>${C.esc(time)}${isOldest ? ' · oldest' : ''}</span></div>
    <div class="wait-card-title">${C.iss(w.title)}</div>
    <div class="wait-card-meta">${C.esc(w.meta)}</div>
    ${openBtn}
  </article>`;
}

function renderUndeliveredCards(failed) {
  if (!Array.isArray(failed) || !failed.length) return '';
  const C = ui();
  return `<section class="wait-undelivered" aria-label="Telegram cards not delivered" data-undelivered-cards>
    <div class="wait-undelivered-hd">${C.sg('warn')}<h3>Telegram cards not delivered</h3><span class="hd-n">${failed.length}</span></div>
    <ul class="wait-undelivered-list">${failed.map(item => `<li>${C.iss(item.title)}</li>`).join('')}</ul>
  </section>`;
}

function renderWaitingPanel(model, uiState) {
  const C = ui();
  const { waiting, nowMs, unavailable, authDenied, actionsDisarmed } = model;
  if (unavailable) {
    const tone = authDenied ? 'danger' : 'warn';
    const heading = authDenied ? 'Session authorization required' : 'Workboard unavailable';
    return `<section class="wait-panel" aria-labelledby="wait-panel-title" data-wait-panel data-wait-unavailable="1">
      <header class="panel-hd">
        <h2 class="hd-l" id="wait-panel-title">${C.sg(tone)}<span>Waiting on j3w1</span></h2>
        <span class="hd-r"><span>unavailable</span></span>
      </header>
      <div class="empty inline" data-wait-empty data-focus-id="wait-scroll" tabindex="-1"><span class="eg t-${tone}">${C.sg(tone)}</span><b>${C.esc(heading)}</b><span>${C.esc(waiting.notice)}</span></div>
      <details class="disc recent-ans" data-recent-answers>
        <summary data-focus-id="recent-answers-summary"><span>Recent answers</span><span class="sum-r">unavailable</span></summary>
        <div data-scroll-key="ans-scroll"><p class="dash-quiet-line">${C.esc(waiting.recentAnswers.notice)}</p></div>
      </details>
    </section>`;
  }

  const count = waiting.items.length;
  const emptyUncertain = count === 0 && waiting.workReadIncomplete;
  const countLabel = emptyUncertain ? '—' : count;
  const heading = `${countLabel} waiting on j3w1`;
  const notice = waiting.notice;
  const hasUndelivered = Array.isArray(waiting.undelivered) && waiting.undelivered.length > 0;
  const emptyTone = waiting.complete && !emptyUncertain && !hasUndelivered ? 'ok' : 'neutral';
  const hdGlyph = C.sg(count > 0 || hasUndelivered ? 'warn' : emptyTone);
  const cardLayout = count <= 3 ? 'wait-band-h' : 'wait-scroll t-scroll';
  const emptyHeading = emptyUncertain ? 'Waiting count unknown' : hasUndelivered
    ? 'No delivered item awaits your answer'
    : (waiting.complete ? 'Nothing waits on you' : 'No open item shown');
  const emptyDetail = emptyUncertain ? WAITING_READ_INCOMPLETE : hasUndelivered
    ? 'Check the undelivered Telegram cards above.'
    : (waiting.complete ? 'No open card or step awaits your answer.' : 'Current owner cards could not be fully verified in this read.');
  const body = count > 0
    ? `<div class="${cardLayout}" data-focus-id="wait-scroll" data-scroll-key="wait-scroll" tabindex="0" role="region" aria-label="${C.esc(heading)}">${waiting.items.map((item, i) => renderWaitingCard(item, i, waiting, nowMs, actionsDisarmed)).join('')}</div>`
    : `<div class="empty inline" data-wait-empty data-focus-id="wait-scroll" tabindex="-1"><span class="eg t-${emptyTone}">${C.sg(emptyTone)}</span><b>${C.esc(emptyHeading)}</b><span>${C.esc(emptyDetail)}</span></div>`;

  const ans = waiting.recentAnswers;
  const ansSummary = `Recent answers · ${ans.rows.length} of ${ans.total}`;
  const ansRows = ans.rows.length
    ? `<div class="ans-list">${ans.rows.map(r => `<div class="ans-row"><span class="at">${C.esc(r.time)}</span><span>${C.iss(r.title)}<small> · ${C.esc(r.delivery)}</small></span><span class="ans-a">${C.esc(r.answer)}</span></div>`).join('')}</div>`
    : `<p class="dash-quiet-line">${C.esc(ans.notice || 'No recent answers in this read.')}</p>`;
  const ansNotice = ans.rows.length && ans.notice ? `<p class="dash-notice" role="status">${C.esc(ans.notice)}</p>` : '';

  return `<section class="wait-panel" aria-labelledby="wait-panel-title" data-wait-panel>
    <header class="panel-hd">
      <h2 class="hd-l" id="wait-panel-title">${hdGlyph}<span>${C.esc(heading)}</span></h2>
      <span class="hd-r"><span>oldest first</span></span>
    </header>
    ${notice ? `<p class="dash-notice" role="status">${C.esc(notice)}</p>` : ''}
    ${renderUndeliveredCards(waiting.undelivered)}
    ${body}
    <details class="disc recent-ans" data-recent-answers${uiState.recentAnswersOpen ? ' open' : ''}>
      <summary data-focus-id="recent-answers-summary"><span>${C.esc(ansSummary)}</span><span class="sum-r">newest first</span></summary>
      <div class="t-scroll" data-scroll-key="ans-scroll">${ansNotice}${ansRows}</div>
    </details>
  </section>`;
}

function renderFlowAndLook(model, uiState) {
  const C = ui();
  if (model.unavailable || !model.flow || !model.look) {
    return `<section class="panel" aria-label="Flow and exceptions">
      <header class="panel-hd"><h2 class="hd-l">Flow and exceptions</h2></header>
      <p class="dash-quiet-line">${C.esc(model.authDenied ? 'Authorization required.' : 'Flow and exception counts unavailable.')}</p>
    </section>`;
  }

  const { flow, look } = model;
  const qhOpen = Boolean(uiState.qhOpen);
  const partial = Boolean(flow.partial);
  const plus = partial ? '+' : '';

  const stages = [
    ['open', flow.open, 'neutral'], ['queued', flow.queued, 'queued'],
    ['working', flow.working, 'working'], ['in review', flow.review, 'review'],
    ['delivered', flow.delivered, 'ok'], ['closed 7d', flow.closed7d, 'ok'],
  ];
  const scale = Math.max(1, ...stages.map(([, count]) => count));
  const stageMedians = flow.stageMedians;
  const stageCells = stages.map(([label, count, glyph]) => {
    const disclosure = label === 'queued' && (count > 0 || partial);
    const barWidth = count ? Math.max(2, Math.round(100 * count / scale)) : 0;
    let medHtml = '';
    if (stageMedians) {
      const mins = stageMedians.byStage[label] || 0;
      const isSlow = stageMedians.slowest === label && mins > 0;
      medHtml = `<span class="fm${isSlow ? ' is-slow' : ''}" data-stage-med="${C.esc(label)}">${mins ? `<span>${C.esc(formatMedianMinutes(mins))}</span>${isSlow ? ' <span>slowest</span>' : ''}` : '&nbsp;'}</span>`;
    }
    const content = `<span class="fn">${count}${plus}</span><span class="fl">${C.sg(glyph)}<span>${label}</span>${disclosure ? '<i class="qh-tri" aria-hidden="true"></i>' : ''}</span>
      <span class="mem-bar-track" aria-hidden="true"><span class="mem-bar-fill" style="width:${barWidth}%"></span></span>${medHtml}`;
    return disclosure
      ? `<button type="button" class="f-stage qh-ctl" data-qh-toggle data-focus-id="qh-queued" aria-expanded="${qhOpen}" aria-controls="queue-holds">${content}</button>`
      : `<div class="f-stage">${content}</div>`;
  }).join('');

  const pausedCell = (look.paused > 0 || partial)
    ? `<button type="button" class="look-cell${look.paused > 0 ? ' has-pause' : ''} qh-ctl" data-qh-toggle data-focus-id="qh-paused" aria-expanded="${qhOpen ? 'true' : 'false'}" aria-controls="queue-holds"><span class="ln">${look.paused}${plus}</span><span class="ll"><span>paused</span><i class="qh-tri" aria-hidden="true"></i></span></button>`
    : `<div class="look-cell"><span class="ln">0</span><span class="ll"><span>paused</span></span></div>`;

  const lookNote = look.note
    ? `<div class="look-note">${C.sg(look.note.tone)}<span>${C.iss(look.note.work)}${look.note.detail ? ` · ${C.esc(look.note.detail)}` : ''}</span></div>`
    : '';
  const flowRightBits = [
    partial && (flow.omitted > 0 ? `${plural(flow.omitted, 'work item')} omitted` : 'partial read'),
    flow.unknown > 0 && `${plural(flow.unknown, 'item')} unobserved`,
  ].filter(Boolean);
  const flowRightNote = flowRightBits.length
    ? `<span class="hd-r"><span>${C.esc(flowRightBits.join(' · '))}</span></span>`
    : stageMedians
      ? `<span class="hd-r fm-note"><span>under each stage: median time in it, 7 days</span></span>`
      : '';
  const partialBanner = partial
    ? `<p class="dash-notice" role="status" data-flow-partial="1">${C.esc(flow.omitted > 0 ? `Counts are lower bounds: ${plural(flow.omitted, 'work item')} omitted to fit this reply.` : 'Counts are lower bounds: some work items were omitted to fit this reply.')}</p>`
    : '';

  return `<section class="panel" aria-label="Flow and exceptions"${partial ? ' data-work-partial="1"' : ''}>
    <div class="flow-grid">
      <div>
        <header class="panel-hd flush"><h2 class="hd-l">Flow, open to closed <span class="hd-n">${flow.total}${plus} in 7 days${partial ? ' (partial)' : ''}</span></h2>${flowRightNote}</header>
        <div class="funnel-stages">${stageCells}</div>
      </div>
      <div>
        <header class="panel-hd flush"><h2 class="hd-l">Needs a look <span class="hd-n">${look.total}${plus}</span></h2></header>
        <div class="look-grid">
          <div class="look-cell${look.blocked > 0 ? ' has-issue' : ''}"><span class="ln">${look.blocked}${plus}</span><span class="ll">${look.blocked > 0 ? C.sg('danger') : ''}<span>blocked</span></span></div>
          <div class="look-cell${look.failed > 0 ? ' has-issue' : ''}"><span class="ln">${look.failed}${plus}</span><span class="ll">${look.failed > 0 ? C.sg('danger') : ''}<span>failed</span></span></div>
          <div class="look-cell${look.silent > 0 ? ' has-issue' : ''}"><span class="ln">${look.silent}${plus}</span><span class="ll">${look.silent > 0 ? C.sg('warn') : ''}<span>silent</span></span></div>
          ${pausedCell}
        </div>
        ${lookNote}
      </div>
    </div>
    ${partialBanner}
  </section>
  ${queueHolds(model.queueHolds.paused, model.queueHolds.queued, { open: qhOpen, partial, omitted: flow.omitted })}`;
}

function renderPodWaitsPanel(model) {
  const C = ui();
  const waits = model.podWaits || { status: 'unavailable', items: [], omitted: 0 };
  if (model.unavailable || waits.status !== 'ok') {
    return `<section class="panel is-empty-quiet" aria-labelledby="pod-waits-panel-title" data-pod-waits-panel data-pod-waits-unavailable="1">
      <header class="panel-hd">
        <h2 class="hd-l" id="pod-waits-panel-title">Pod waits <span class="hd-n">—</span></h2>
      </header>
      <p class="dash-quiet-line">Waits unavailable</p>
    </section>`;
  }
  const items = waits.items;
  const empty = items.length === 0;
  const body = empty
    ? `<p class="dash-quiet-line">No current Pod waits.</p>`
    : `<div class="data-list">${items.map(w => {
      const answerAttr = w.ownerAnswer ? ` data-wait-owner-answer="${C.esc(w.ownerAnswer)}"` : '';
      const unverified = w.ownerAnswer === 'unverified';
      const answerFlag = unverified ? C.st('warn', 'answer not verified') : '';
      const warningAttr = w.warning ? ` data-wait-warning="${C.esc(w.warning)}"` : '';
      const warningFlag = w.warning ? C.st('warn', w.warning) : '';
      return `<div class="data-row" data-pod-wait-row data-wait-type="${C.esc(w.type)}"${w.stale ? ' data-wait-stale="1"' : ''}${warningAttr}${answerAttr}${unverified ? ' data-wait-answer-unverified="1"' : ''}>
        <span class="wt-left">${w.repository ? C.repo(w.repository) : ''}<span class="wt-branch" data-wait-objective>${C.esc(w.objective)}</span><span class="wt-when" data-wait-type-label>${C.esc(w.type)}</span><code class="wt-branch" data-wait-value>${C.esc(w.value)}</code></span>
        <span class="dash-row-end"><span class="wt-when" data-wait-age>${C.esc(w.age)}</span>${warningFlag}${answerFlag}${w.stale ? C.st('warn', 'stale') : ''}</span>
      </div>`;
    }).join('')}</div>`;
  return `<section class="panel${empty ? ' is-empty-quiet' : ''}" aria-labelledby="pod-waits-panel-title" data-pod-waits-panel data-empty="${empty ? '1' : '0'}">
    <header class="panel-hd">
      <h2 class="hd-l" id="pod-waits-panel-title">Pod waits <span class="hd-n">${items.length}</span></h2>
      ${empty ? '' : '<span class="hd-r"><span>wait age · stale &gt; 30m</span></span>'}
    </header>
    ${body}
  </section>`;
}

function renderTimelinePanel(model) {
  const C = ui();
  const { timeline, unavailable } = model;
  const legend = `<span class="hd-r">
    <span class="tl-key"><i class="tl-seg k-working" aria-hidden="true"></i><span>working</span></span>
    <span class="tl-key"><i class="tl-seg k-review" aria-hidden="true"></i><span>in review</span></span>
    <span class="tl-key"><i class="tl-seg k-delivered" aria-hidden="true"></i><span>delivered</span></span>
    <span class="tl-key"><i class="tl-seg k-failed" aria-hidden="true"></i><span>failed</span></span>
  </span>`;
  const listHtml = unavailable
    ? `<p class="dash-quiet-line">Timeline unavailable.</p>`
    : timeline.rows.length
      ? `<div class="tl-list">${timeline.rows.map(row => {
        const segsHtml = row.segs.map(s => `<i class="tl-seg k-${C.esc(s.kind)}" style="left:${s.left}%;width:${s.width}%"></i>`).join('');
        const ptsHtml = row.points.map(p => `<i class="tl-pt k-${C.esc(p.kind)}" data-point-kind="${C.esc(p.pointKind)}" style="left:${p.left}%"></i>`).join('');
        const inner = `<span class="tl-id-col">${C.repo(row.repo)}<span class="tl-name">${C.iss(row.label)}</span></span>
          <span class="tl-lane"><span class="tl-track" aria-hidden="true">${segsHtml}${ptsHtml}<i class="tl-now"></i></span>${row.note ? `<span class="tl-note">${C.esc(row.note)}</span>` : ''}</span>
          <span class="tl-st">${C.st(row.tone, row.word)}</span>
          <span class="tl-dur">${C.esc(row.dur)}</span>`;
        const rowAttr = row.id ? ` data-dashboard-row="${C.esc(row.id)}" data-focus-id="${C.esc(stableFocusKey('tl-row', row.id))}"` : '';
        return row.href
          ? `<a class="tl-row"${rowAttr} href="${C.url(row.href)}" target="_blank" rel="noopener noreferrer">${inner}</a>`
          : `<div class="tl-row"${rowAttr} tabindex="-1">${inner}</div>`;
      }).join('')}</div>
      <div class="tl-axis" aria-hidden="true"><span></span><span class="ticks">${timeline.ticks.map(t => `<span class="tl-tick${t.left === 0 ? ' is-start' : ''}" data-tick-left="${t.left}" style="left:${t.left}%">${C.esc(t.label)}</span>`).join('')}<span class="now">${C.esc(timeline.nowLabel)}</span></span><span></span><span></span></div>`
      : `<p class="dash-quiet-line">No dated state change today.</p>`;

  return `<section class="panel" aria-labelledby="timeline-panel-title" data-timeline-panel>
    <header class="panel-hd">
      <h2 class="hd-l" id="timeline-panel-title">Today, item by item <span class="hd-n">${unavailable ? '—' : timeline.rows.length}</span></h2>
      ${legend}
    </header>
    ${listHtml}
  </section>`;
}

function renderShippedPanel(model, uiState = {}) {
  const C = ui();
  if (model.unavailable || !model.shipped.days.length) {
    return `<section class="panel" aria-labelledby="shipped-panel-title" data-shipped-panel>
      <header class="panel-hd">
        <h2 class="hd-l" id="shipped-panel-title">Shipped per day <span class="hd-n">last 14 days</span></h2>
      </header>
      <p class="dash-quiet-line">Shipped history unavailable.</p>
    </section>`;
  }

  const chart = renderShippedBarChart(model.shipped, {
    id: 'shipped14',
    caption: `Releases shipped per day, last ${model.shipped.days.length} days`,
    numbersOpen: Boolean(uiState.shipNumsOpen),
  });
  const summary = formatShippedSummary(model.shipped);

  return `<section class="panel" aria-labelledby="shipped-panel-title" data-shipped-panel>
    <header class="panel-hd">
      <h2 class="hd-l" id="shipped-panel-title">Shipped per day <span class="hd-n">last 14 days</span></h2>
      <span class="hd-r" data-ship-summary>${C.esc(summary)}</span>
    </header>
    <div class="panel-body">${chart}</div>
  </section>`;
}

function renderSleepingState(w) {
  const C = ui();
  if (w.branchState === 'merged') return C.gitSym('merge', 'merged');
  if (w.branchState === 'unmerged') return C.gitSym('unmerged', 'not merged');
  if (w.branchState === 'detached') return C.st('neutral', 'detached');
  return C.st('neutral', 'status unknown');
}

function renderSleepingCard(model, uiState) {
  const C = ui();
  if (model.unavailable || model.sleeping.unavailable) {
    const msg = model.unavailable ? 'Sleeping work unavailable.' : (model.sleeping.note || 'Sleeping work unavailable.');
    return `<section class="panel is-empty-quiet" aria-labelledby="sleeping-panel-title" data-sleeping-card data-empty="1" data-sleeping-unavailable="1">
      <header class="panel-hd"><h2 class="hd-l" id="sleeping-panel-title">Sleeping work <span class="hd-n">—</span></h2></header>
      <p class="dash-quiet-line">${C.esc(msg)}</p>
    </section>`;
  }
  const { visible, hasMore } = sliceCardRows(model.sleeping.rows, uiState.showAllSleeping);
  const trueTotal = model.sleeping.total;
  const empty = trueTotal === 0;
  const rowsLoaded = model.sleeping.rows.length;
  const body = empty
    ? `<p class="dash-quiet-line">No sleeping worktrees.</p>`
    : rowsLoaded === 0
      ? `<p class="dash-quiet-line">${C.esc(`${plural(trueTotal, 'sleeping worktree')} (rows not included in this read).`)}</p>`
      : `<div class="data-list">${visible.map(w => `<div class="data-row">
        <span class="wt-left">${C.repo(w.repo)}<span class="wt-branch">${C.esc(w.branch)}</span></span>
        <span class="dash-row-end">${w.age ? `<span class="wt-when">${C.esc(w.age)}</span>` : ''}${w.countsKnown ? C.diff(w.add, w.del) : `<span class="wt-when">ahead/behind unknown</span>`}${renderSleepingState(w)}</span>
      </div>`).join('')}</div>`;
  const showFooter = hasMore || trueTotal > visible.length;
  const toggleBtn = hasMore
    ? `<button type="button" class="btn sm" data-show-all="sleeping" data-focus-id="show-all-sleeping">${C.esc(uiState.showAllSleeping ? 'Show 5' : rowsLoaded === trueTotal ? `Show all ${trueTotal}` : `Show ${rowsLoaded} of ${trueTotal}`)}</button>`
    : '';
  const foot = showFooter
    ? `<footer class="panel-foot"><span>${C.esc(`Showing ${visible.length} of ${trueTotal}${model.sleeping.partial && trueTotal === rowsLoaded ? '+' : ''}`)}</span>${toggleBtn}</footer>`
    : '';
  return `<section class="panel${empty ? ' is-empty-quiet' : ''}" aria-labelledby="sleeping-panel-title" data-sleeping-card data-empty="${empty ? '1' : '0'}">
    <header class="panel-hd">
      <h2 class="hd-l" id="sleeping-panel-title">Sleeping work <span class="hd-n">${trueTotal}</span></h2>
      ${empty ? '' : '<span class="hd-r"><span>most unmerged commits first, then oldest</span></span>'}
    </header>
    ${body}${foot}
  </section>`;
}

function renderReleasesCard(model) {
  const C = ui();
  if (model.unavailable) {
    return `<section class="panel is-empty-quiet" aria-labelledby="releases-panel-title" data-releases-card data-empty="1">
      <header class="panel-hd"><h2 class="hd-l" id="releases-panel-title">Releases <span class="hd-n">—</span></h2></header>
      <p class="dash-quiet-line">Releases unavailable.</p>
    </section>`;
  }
  const visible = model.releases.rows.slice(0, CARD_ROW_LIMIT);
  const total = model.releases.total;
  const truncated = Boolean(model.releases.truncated);
  const empty = total === 0 && !truncated;
  const hasMore = total > CARD_ROW_LIMIT || truncated;
  const headCount = truncated ? (total > 0 ? `${total}+ recent` : 'partial') : `${total} recent`;
  const body = empty
    ? `<p class="dash-quiet-line">No recent releases.</p>`
    : visible.length === 0
      ? `<p class="dash-quiet-line">Release catalog rows were omitted to fit this read.</p>`
      : `<div class="data-list">${visible.map(r => {
        const inner = `<span class="wt-left"><span class="ver">${C.esc(r.version)}</span><span>${C.iss(r.summary)}</span></span>
        <span class="dash-row-end"><span class="wt-when">${C.esc(r.when)}</span>${C.st(r.statusTone, r.statusWord)}</span>`;
        const href = releaseDetailHref(r.version);
        return href
          ? `<a class="data-row" href="${C.url(href)}" data-release-row="${C.esc(r.version)}">${inner}</a>`
          : `<div class="data-row" data-release-row="${C.esc(r.version)}">${inner}</div>`;
      }).join('')}</div>`;
  const footCount = truncated
    ? (visible.length > 0 ? `Showing ${visible.length} of ${total}+ OS` : 'Full catalog on Releases')
    : `Showing ${visible.length} of ${total}`;
  const linkLabel = truncated ? 'Show all releases' : `All ${total} releases`;
  const foot = hasMore
    ? `<footer class="panel-foot"><span>${C.esc(footCount)}</span><a class="btn sm" href="/releases" data-show-all="releases" data-focus-id="show-all-releases">${C.esc(linkLabel)}</a></footer>`
    : '';
  return `<section class="panel${empty ? ' is-empty-quiet' : ''}" aria-labelledby="releases-panel-title" data-releases-card data-empty="${empty ? '1' : '0'}">
    <header class="panel-hd">
      <h2 class="hd-l" id="releases-panel-title">Releases <span class="hd-n">${C.esc(headCount)}</span></h2>
      ${empty ? '' : '<span class="hd-r"><span>newest first</span></span>'}
    </header>
    ${body}${foot}
  </section>`;
}

function renderWeeklyDeliveryCard(model) {
  const C = ui();
  const wd = model.weeklyDelivery;
  if (model.unavailable || !wd || !wd.available) {
    return `<section class="panel is-empty-quiet" aria-labelledby="weekly-delivery-title" data-weekly-delivery-card data-empty="1">
      <header class="panel-hd"><h2 class="hd-l" id="weekly-delivery-title">Weekly delivery <span class="hd-n">—</span></h2></header>
      <p class="dash-quiet-line">${C.esc(wd?.notice || 'Weekly delivery counters unavailable.')}</p>
    </section>`;
  }
  const rowsHtml = wd.weeks.map(w => {
    const detail = w.summary.startsWith(`${w.week}: `) ? w.summary.slice(w.week.length + 2) : w.summary;
    return `
    <div class="data-row" data-weekly-row="${C.esc(w.week)}" data-weekly-coverage="${C.esc(w.coverage)}">
      <span class="wt-left"><span class="ver">${C.esc(w.week)}</span><span>${C.esc(detail)}</span></span>
      <span class="dash-row-end">${C.st(w.tone, w.coverageLabel)}</span>
    </div>`;
  }).join('');
  return `<section class="panel" aria-labelledby="weekly-delivery-title" data-weekly-delivery-card data-empty="0">
    <header class="panel-hd">
      <h2 class="hd-l" id="weekly-delivery-title">Weekly delivery <span class="hd-n">${C.esc(plural(wd.weeks.length, 'week'))}</span></h2>
      <span class="hd-r"><span>China ISO week · Watch &amp; start-ready</span></span>
    </header>
    <div class="data-list">${rowsHtml}</div>
  </section>`;
}

function renderFoldBoard(model, uiState) {
  const C = ui();
  const sleepingEmpty = model.unavailable || model.sleeping.unavailable || model.sleeping.total === 0;
  const releasesEmpty = model.unavailable || (!model.releases.truncated && model.releases.total === 0);
  const oneEmpty = sleepingEmpty !== releasesEmpty;
  const sleepingLabel = model.sleeping.unavailable
    ? 'unavailable'
    : `${model.sleeping.total}${model.sleeping.partial && model.sleeping.total === model.sleeping.rows.length ? '+' : ''}`;
  const releasesLabel = model.releases.truncated
    ? (model.releases.total > 0 ? `${model.releases.total}+` : 'partial')
    : String(model.releases.total);
  const summary = model.unavailable
    ? 'Sleeping work, releases and weekly delivery'
    : `Sleeping work (${sleepingLabel}), releases (${releasesLabel}) and weekly delivery`;
  return `<details class="disc fold-box dash-fold" data-fold-board${uiState.foldOpen ? ' open' : ''}>
    <summary data-focus-id="fold-board-summary"><span>${C.esc(summary)}</span></summary>
    <div class="dash-fold-body">
      <div class="pair-row${oneEmpty ? ' has-one-empty' : ''}">
        ${renderSleepingCard(model, uiState)}
        ${renderReleasesCard(model)}
      </div>
      ${renderWeeklyDeliveryCard(model)}
    </div>
  </details>`;
}

export function renderDashboardMarkup(model, uiState = {}) {
  const C = ui();
  const noticeClass = model.authDenied ? 'dash-notice is-danger' : 'dash-notice';
  return `
  <main class="dash" aria-label="Dashboard">
    ${renderSinceStrip(model.since)}
    ${renderVersionRow(model.versions, Boolean(uiState.verPopOpen))}
    ${model.staleNotice ? `<p class="${noticeClass}" role="status">${C.esc(model.staleNotice)}</p>` : ''}
    ${renderKpiStrip(model)}
    <div class="board">
      <div class="b-ops">
        ${renderWaitingPanel(model, uiState)}
        ${renderFlowAndLook(model, uiState)}
        ${renderPodWaitsPanel(model)}
        ${renderPriorityQueue(model.priorityQueue, C)}
        ${renderReleaseQueue(model.releaseQueue, C)}
        ${renderTimelinePanel(model)}
      </div>
      <div class="b-del">
        ${renderShippedPanel(model, uiState)}
        ${renderFoldBoard(model, uiState)}
      </div>
    </div>
    <span class="vh" role="status" aria-live="polite" aria-atomic="true" data-copy-status></span>
  </main>`;
}

// ---- Live DOM controller: uses shared ce-work-read.js reader, focus/scroll preservation ----

function clampPopover(root) {
  const pop = root.querySelector('[data-ver-pop]');
  const btn = root.querySelector('[data-ver-toggle]');
  if (!pop || !btn || pop.hidden) return;
  pop.style.left = '';
  pop.style.right = '0';
  const vp = root.closest('[data-page-root]') || root;
  const vpRect = vp.getBoundingClientRect();
  const popRect = pop.getBoundingClientRect();
  if (popRect.left < vpRect.left + 8) {
    const shift = Math.ceil(vpRect.left + 8 - popRect.left);
    pop.style.right = `${-shift}px`;
  }
}

function syncWaitingCap(root) {
  const waitPanel = root.querySelector('[data-wait-panel]');
  const tlPanel = root.querySelector('[data-timeline-panel]');
  if (!waitPanel || !tlPanel) return;
  const tlHeight = Math.floor(tlPanel.getBoundingClientRect().height);
  if (tlHeight <= 0) return;

  const hd = waitPanel.querySelector(':scope > .panel-hd');
  const notice = waitPanel.querySelector(':scope > .dash-notice');
  const undelivered = waitPanel.querySelector(':scope > [data-undelivered-cards]');
  const empty = waitPanel.querySelector(':scope > [data-wait-empty]');
  const waitScroll = waitPanel.querySelector(':scope > [data-scroll-key="wait-scroll"]');
  const ans = waitPanel.querySelector(':scope > .recent-ans');
  const ansSummary = ans?.querySelector(':scope > summary');
  const ansScroll = ans?.querySelector('[data-scroll-key="ans-scroll"]');

  const hdH = hd ? hd.getBoundingClientRect().height : 0;
  const noticeH = notice ? notice.getBoundingClientRect().height : 0;
  const undeliveredH = undelivered ? undelivered.getBoundingClientRect().height : 0;
  const emptyH = empty ? empty.getBoundingClientRect().height : 0;
  const ansSumH = ansSummary ? ansSummary.getBoundingClientRect().height : 0;
  const chromeH = Math.ceil(hdH + noticeH + undeliveredH + ansSumH + 4);

  waitPanel.setAttribute('data-capped', '1');

  if (waitScroll) {
    const available = Math.max(0, Math.floor(tlHeight - chromeH));
    const ansCap = ans?.open && ansScroll ? Math.max(MIN_ANS_SCROLL_HEIGHT, Math.floor(available * 0.45)) : 0;
    const waitCap = Math.max(MIN_WAIT_SCROLL_HEIGHT, available - ansCap);
    const panelCap = Math.max(tlHeight, chromeH + waitCap + ansCap);
    waitPanel.style.setProperty('--wait-panel-cap', `${panelCap}px`);
    waitPanel.style.setProperty('--wait-cap', `${waitCap}px`);
    waitPanel.style.setProperty('--ans-cap', `${ansCap}px`);
  } else {
    const baseChrome = chromeH + Math.ceil(emptyH);
    if (ans?.open && ansScroll) {
      const naturalAns = Math.floor(tlHeight - baseChrome);
      const ansCap = Math.max(MIN_ANS_SCROLL_HEIGHT, naturalAns);
      const panelCap = Math.max(tlHeight, baseChrome + ansCap);
      waitPanel.style.setProperty('--wait-panel-cap', `${panelCap}px`);
      waitPanel.style.setProperty('--wait-cap', '0px');
      waitPanel.style.setProperty('--ans-cap', `${ansCap}px`);
    } else {
      const panelCap = Math.max(tlHeight, baseChrome);
      waitPanel.style.setProperty('--wait-panel-cap', `${panelCap}px`);
      waitPanel.style.setProperty('--wait-cap', '0px');
      waitPanel.style.setProperty('--ans-cap', '0px');
    }
  }
}

function configureDashboardTopBar(page) {
  const bar = page?.querySelector(':scope > .utb');
  if (!bar || bar.dataset.dashBarConfigured === '1') return;
  bar.dataset.dashBarConfigured = '1';

  // Wire narrow place switcher to the native links.
  const placeBtn = bar.querySelector('.utb-place');
  if (placeBtn && typeof window.CESite?.nodes === 'function') {
    const C = ui();
    const wrap = document.createElement('span');
    wrap.className = 't-sel-wrap utb-place-wrap';
    placeBtn.setAttribute('aria-expanded', 'false');
    placeBtn.setAttribute('aria-controls', 'dash-place-menu');
    placeBtn.setAttribute('data-place-toggle', '');
    placeBtn.replaceWith(wrap);
    wrap.append(placeBtn);
    const menuMarkup = `<div class="menu utb-place-menu" id="dash-place-menu" data-place-menu role="menu" aria-label="Switch page" hidden>${PLACE_LINKS.map(([key, label, icon, href]) =>
      `<a class="menu-item" role="menuitem" href="${C.url(href)}"${key === 'work' ? ' aria-current="page"' : ''}>${C.ic(icon, 'ic-sm')}<span>${C.esc(label)}</span></a>`
    ).join('')}</div>`;
    wrap.append(window.CESite.nodes(menuMarkup));
  }
}

function closePlaceMenu(page, { restoreFocus = false } = {}) {
  const bar = page?.querySelector(':scope > .utb');
  const menu = bar?.querySelector('[data-place-menu]');
  const btn = bar?.querySelector('[data-place-toggle]');
  if (!menu || menu.hidden) return false;
  menu.hidden = true;
  if (btn) {
    btn.setAttribute('aria-expanded', 'false');
    if (restoreFocus) btn.focus({ preventScroll: true });
  }
  return true;
}

function togglePlaceMenu(page) {
  const bar = page?.querySelector(':scope > .utb');
  const menu = bar?.querySelector('[data-place-menu]');
  const btn = bar?.querySelector('[data-place-toggle]');
  if (!menu || !btn) return;
  const open = menu.hidden;
  if (open) {
    closeTopBarInbox(page);
    window.CESite?.closeMoreMenu?.(page);
  }
  menu.hidden = !open;
  btn.setAttribute('aria-expanded', String(open));
  if (open) menu.querySelector('a.menu-item')?.focus({ preventScroll: true });
}

function capturePreservedState(root, page) {
  const active = document.activeElement;
  let focusId = null;
  let inboxFocus = null;
  const bar = page?.querySelector(':scope > .utb');
  const inbox = bar?.querySelector('[data-inbox]');
  const inboxBody = inbox?.querySelector('.inbox-body');
  const inboxScrollTop = inboxBody ? inboxBody.scrollTop : null;

  if (active && inbox && inbox.contains(active)) {
    if (active.matches('[data-inbox-toggle]')) {
      inboxFocus = { kind: 'close' };
    } else if (active.matches('a.lrow[href]')) {
      inboxFocus = {
        kind: 'row',
        href: active.getAttribute('href') || '',
        title: active.querySelector('.lrow-t')?.textContent || '',
      };
    } else if (active === inboxBody) {
      inboxFocus = { kind: 'body' };
    } else {
      inboxFocus = { kind: 'dialog' };
    }
  } else if (active && root.contains(active)) {
    focusId = active.getAttribute('data-focus-id') || null;
  }

  const scrolls = new Map();
  for (const el of root.querySelectorAll('[data-scroll-key]')) {
    scrolls.set(el.dataset.scrollKey, { top: el.scrollTop, left: el.scrollLeft });
  }
  return { focusId, inboxFocus, inboxScrollTop, scrolls, winY: window.scrollY };
}

function restorePreservedState(root, page, saved) {
  if (!saved) return;
  for (const [key, pos] of saved.scrolls) {
    const el = root.querySelector(`[data-scroll-key="${key}"]`);
    if (el) {
      el.scrollTop = pos.top;
      el.scrollLeft = pos.left;
    }
  }
  const bar = page?.querySelector(':scope > .utb');
  const inbox = bar?.querySelector('[data-inbox]');
  if (inbox && saved.inboxScrollTop !== null) {
    const body = inbox.querySelector('.inbox-body');
    if (body) body.scrollTop = saved.inboxScrollTop;
  }
  if (saved.inboxFocus && inbox) {
    let target = null;
    if (saved.inboxFocus.kind === 'close') {
      target = inbox.querySelector('[data-inbox-toggle]');
    } else if (saved.inboxFocus.kind === 'row') {
      const links = [...inbox.querySelectorAll('a.lrow[href]')];
      target = links.find(a => a.getAttribute('href') === saved.inboxFocus.href
        && (a.querySelector('.lrow-t')?.textContent || '') === saved.inboxFocus.title)
        || links.find(a => a.getAttribute('href') === saved.inboxFocus.href)
        || inbox.querySelector('.inbox-body')
        || inbox.querySelector('[data-inbox-toggle]');
    } else if (saved.inboxFocus.kind === 'body') {
      target = inbox.querySelector('.inbox-body');
    } else {
      target = inbox;
    }
    if (target && typeof target.focus === 'function') target.focus({ preventScroll: true });
  } else if (saved.focusId) {
    const target = [...root.querySelectorAll('[data-focus-id]')].find(el => el.dataset.focusId === saved.focusId);
    if (target && !target.disabled && typeof target.focus === 'function') {
      target.focus({ preventScroll: true });
    } else if (saved.focusId.startsWith('shipped14-day:')) {
      (root.querySelector('[data-shipped-panel] .ship-col[data-ship-day]')
        || root.querySelector('[data-shipped-panel] [data-focus-id="ship-nums-summary"]'))?.focus({ preventScroll: true });
    } else if (saved.focusId.startsWith('card:') || saved.focusId.startsWith('step:') || saved.focusId.startsWith('work:')) {
      root.querySelector('[data-focus-id="wait-scroll"]')?.focus({ preventScroll: true });
    }
  }
  if (Number.isFinite(saved.winY) && window.scrollY !== saved.winY) {
    window.scrollTo(window.scrollX, saved.winY);
  }
}

function replaceDashboard(element, markup) {
  replaceWithCssom(element, markup, /^(height|width|left|bottom|--gut|--gut-n|grid-template-columns)$/);
}

function openTopBarInbox(page, inbox, { focus = true, mode = 'ready' } = {}) {
  if (mode === 'ready' && inbox.notice) {
    openWorkInbox(page, inbox, { focus, mode });
    return;
  }
  const bar = page?.querySelector(':scope > .utb');
  const btn = bar?.querySelector('.utb-inbox[data-inbox-toggle]');
  if (!bar || !btn || typeof window.CESite?.nodes !== 'function') return;
  closePlaceMenu(page);
  window.CESite?.closeMoreMenu?.(page);
  for (const existing of bar.querySelectorAll('[data-inbox]')) existing.remove();
  const C = ui();
  const id = btn.getAttribute('aria-controls') || 'inbox-work';
  let markup = '';
  if (mode === 'ready' && !inbox.emptyUncertain) {
    markup = C.rmR(C.raw(C.inboxList(inbox, id)));
  } else {
    const title = mode === 'loading' ? 'Loading Needs you…'
      : mode === 'denied' ? 'Session authorization required'
        : mode === 'ready' ? 'Needs you count unknown' : 'Needs you unavailable';
    const detail = mode === 'loading' ? 'Waiting for the initial Workboard read.'
      : mode === 'denied' ? 'Sign in again to view open owner items.'
        : mode === 'ready' ? WAITING_READ_INCOMPLETE : 'Open items will appear once the Workboard read succeeds.';
    const tone = mode === 'denied' ? 'danger' : 'neutral';
    markup = `<div class="inbox" id="${C.esc(id)}" role="dialog" aria-label="Needs you" data-inbox tabindex="-1">
      <div class="inbox-hd"><h3>Needs you <span class="hd-n">—</span></h3><button type="button" class="btn ghost ibtn sm" data-inbox-toggle aria-label="Close the list">${C.ic('close', 'ic-xs')}</button></div>
      <div class="inbox-body t-scroll" tabindex="0" role="region" aria-label="Needs you"><div class="empty inline"><span class="eg t-${tone}">${C.sg(tone)}</span><b>${C.esc(title)}</b><span>${C.esc(detail)}</span></div></div>
    </div>`;
  }
  const fragment = window.CESite.nodes(markup);
  for (const link of fragment.querySelectorAll('a.lrow[href]')) {
    const rawHref = link.getAttribute('href') || '';
    const safe = safeLocalHref(rawHref.startsWith('#/') ? rawHref.slice(1) : rawHref);
    link.setAttribute('href', safe || '/');
  }
  bar.append(fragment);
  btn.setAttribute('aria-expanded', 'true');
  if (focus) bar.querySelector('[data-inbox] [data-inbox-toggle]')?.focus({ preventScroll: true });
}

function closeTopBarInbox(page, { restoreFocus = false } = {}) {
  const bar = page?.querySelector(':scope > .utb');
  const open = bar?.querySelector('[data-inbox]');
  if (!open) return false;
  open.remove();
  const btn = bar.querySelector('.utb-inbox[data-inbox-toggle]');
  if (btn) {
    btn.setAttribute('aria-expanded', 'false');
    if (restoreFocus) btn.focus({ preventScroll: true });
  }
  return true;
}

function syncInboxUncertainty(page, inbox) {
  const toggle = page.querySelector(':scope > .utb .utb-inbox');
  if (!toggle || !inbox) return;
  if (inbox.emptyUncertain) {
    toggle.setAttribute('aria-label', 'Needs you count unknown');
    toggle.setAttribute('data-inbox-count', '—');
  } else if (inbox.coverage === 'partial') {
    const total = inbox.cards.length + inbox.posts.length;
    toggle.setAttribute('aria-label', `Needs you: at least ${total} open items`);
    toggle.setAttribute('data-inbox-count', `${total}+`);
    const number = toggle.querySelector('.utb-inbox-n > span:last-child');
    if (number) number.textContent = `${total}+`;
  }
}

export function syncTopBar(element, model) {
  const page = element.closest('.page');
  if (!page) return;
  configureDashboardTopBar(page);
  const wasOpen = Boolean(page.querySelector(':scope > .utb [data-inbox]'));
  const inbox = model.unavailable ? { cards: [], posts: [] } : model.inbox;
  window.CESite.drawBar(page, {
    working: !model.unavailable && model.current && model.hasAgents ? model.workingAgents : null,
    at: new Date(model.nowMs),
    inbox,
  });
  syncInboxUncertainty(page, inbox);
  if (wasOpen) {
    const mode = model.authDenied ? 'denied' : model.unavailable ? 'unavailable' : 'ready';
    openTopBarInbox(page, inbox, { focus: false, mode });
  }
}

function readRowHash() {
  if (!window.location.hash.startsWith('#row=')) return '';
  try {
    const requested = decodeURIComponent(window.location.hash.slice(5));
    return requested === cleanText(requested, MAX_SHORT) ? requested : '';
  } catch (error) {
    if (error instanceof URIError) return '';
    throw error;
  }
}

export function mountDashboard(element) {
  const csrf = (document.querySelector('meta[name="ce-csrf"]') || {}).content || '';
  const vp = element.closest('[data-page-root]') || element;
  const page = element.closest('.page');
  configureDashboardTopBar(page);

  const isWide = () => vp.getBoundingClientRect().width >= 600;
  const uiState = {
    verPopOpen: false,
    qhOpen: false,
    recentAnswersOpen: false,
    shipNumsOpen: false,
    foldNarrowOpen: false,
    foldOpen: isWide(),
    showAllSleeping: false,
  };

  let lastModel = null;
  let lastTabs = {};
  let expiryTimer = null;
  let rowId = readRowHash();
  let pendingRowReveal = Boolean(rowId);
  const visitBaselineMs = readLastLookedMs(Date.now());
  let sawFreshBoard = false;

  const clearExpiryTimer = () => {
    if (expiryTimer !== null) {
      clearTimeout(expiryTimer);
      expiryTimer = null;
    }
  };

  const setBarStatus = (status, tone, live) => {
    window.CESite.setStatus(element, { subject: 'work-opt1', status, tone, live });
    syncInboxUncertainty(page, lastModel?.inbox);
  };

  const updateBarStatus = (state = reader.getState()) => {
    if (state.authDenied) {
      setBarStatus('Session expired', 'danger');
      return;
    }
    if ((state.boardInFlight || state.answersInFlight) && lastModel && !lastModel.unavailable) {
      setBarStatus(state.readFailed ? 'Reconnecting…' : 'Updating…', 'ok', 'busy');
      return;
    }
    if (state.boardState === 'transient_error') {
      const label = state.lastGoodClock ? `Read failed · last ${state.lastGoodClock}` : 'Read failed';
      setBarStatus(label, 'warn', 'stale');
      return;
    }
    if (lastModel && !lastModel.unavailable && lastModel.current) {
      setBarStatus('updated ' + lastModel.nowClock, 'ok');
      return;
    }
    if (lastModel && !lastModel.unavailable && !lastModel.current) {
      setBarStatus('stale read', 'warn', 'stale');
      return;
    }
    setBarStatus('not read', 'warn');
  };

  const applyRowSelection = ({ reveal = false } = {}) => {
    for (const el of element.querySelectorAll('[data-dashboard-row][aria-current="true"]')) {
      el.removeAttribute('aria-current');
    }
    if (!rowId) return false;
    const selected = [...element.querySelectorAll('[data-dashboard-row]')].find(r => r.dataset.dashboardRow === rowId);
    if (!selected) return false;
    if (selected.closest('[data-queue-holds]') && !uiState.qhOpen) {
      uiState.qhOpen = true;
      const panel = element.querySelector('[data-queue-holds]');
      if (panel) panel.hidden = false;
      for (const b of element.querySelectorAll('[data-qh-toggle]')) {
        b.setAttribute('aria-expanded', 'true');
      }
    }
    const fold = selected.closest('[data-fold-board]');
    if (fold && !fold.open) {
      fold.dataset.foldSync = 'true';
      fold.open = true;
    }
    selected.setAttribute('aria-current', 'true');
    if (reveal) {
      if (!selected.matches('a[href], button') && !selected.hasAttribute('tabindex')) {
        selected.setAttribute('tabindex', '-1');
      }
      if (typeof selected.scrollIntoView === 'function') {
        selected.scrollIntoView({ block: 'nearest' });
      }
      if (typeof selected.focus === 'function') {
        selected.focus({ preventScroll: true });
      }
    }
    return true;
  };

  const scheduleNextExpiry = model => {
    clearExpiryTimer();
    if (!model || model.unavailable || model.actionsDisarmed || reader.isAuthDenied()) return;
    const now = Date.now();
    let earliest = Infinity;
    if (Number.isFinite(model.waiting.telegramUntilMs)) {
      earliest = Math.min(earliest, model.waiting.telegramUntilMs);
    }
    for (const item of model.waiting.items) {
      if (item.kind === 'card' && Number.isFinite(item.data.expiresAtMs)) {
        earliest = Math.min(earliest, item.data.expiresAtMs);
      }
    }
    for (const item of model.waiting.undelivered || []) {
      if (Number.isFinite(item.expiresAtMs)) {
        earliest = Math.min(earliest, item.expiresAtMs);
      }
    }
    if (!Number.isFinite(earliest)) return;
    const delay = Math.max(0, earliest - now);
    if (delay > REFRESH_MS + 5000) return;
    expiryTimer = setTimeout(() => {
      expiryTimer = null;
      if (!element.isConnected || reader.isAuthDenied() || !reader.getState().boardPayload) return;
      reproject();
    }, delay + 25);
  };

  const draw = (model, tabs = {}) => {
    const saved = lastModel ? capturePreservedState(element, page) : null;
    uiState.foldOpen = isWide() || uiState.foldNarrowOpen;
    if (pendingRowReveal && rowId && !model.unavailable
      && [...model.queueHolds.paused, ...model.queueHolds.queued].some(r => r.id === rowId)) {
      uiState.qhOpen = true;
    }
    lastModel = model;
    lastTabs = tabs;
    syncTopBar(element, model);
    replaceDashboard(element, renderDashboardMarkup(model, uiState));
    globalThis.CESite.patchWorkTabsInPlace(element, 'work', tabs);
    element.removeAttribute('aria-busy');
    syncWaitingCap(element);
    clampPopover(element);
    const shouldReveal = pendingRowReveal;
    const matched = applyRowSelection({ reveal: shouldReveal });
    if (shouldReveal && matched) pendingRowReveal = false;
    if (!(shouldReveal && matched)) {
      restorePreservedState(element, page, saved);
    }
    updateBarStatus();
    if (!model.unavailable && model.current && !model.authDenied) {
      sawFreshBoard = true;
      writeLastLookedMs(Date.now());
    }
    scheduleNextExpiry(model);
  };

  const reproject = (nowMs = Date.now(), state = reader.getState()) => {
    if (state.authDenied) {
      clearExpiryTimer();
      draw(buildDashboardModel(null, null, nowMs, { authDenied: true }));
      return;
    }
    if (!state.boardPayload) {
      draw(buildDashboardModel(null, null, nowMs, { readFailed: state.readFailed }));
      return;
    }
    draw(buildDashboardModel(state.boardPayload, state.answersPayload, nowMs, {
      readFailed: state.readFailed,
      answersFailed: state.answersFailed,
      answersPending: state.needsFreshAnswers,
      lastGoodClock: state.lastGoodClock,
      lastLookedMs: visitBaselineMs,
    }), extractBoardWorkState(state.boardPayload, null, nowMs, { readFailed: state.readFailed }).tabs);
  };

  const scrubPrivateDomForPageHide = () => {
    clearExpiryTimer();
    closeTopBarInbox(page);
    closePlaceMenu(page);
    if (lastModel) {
      lastModel.waiting.recentAnswers = {
        rows: [], total: 0, notice: 'Reauthorizing…', proofs: new Set(), coverage: 'unavailable', authorized: false,
      };
      lastModel.actionsDisarmed = true;
    }
    const ansEl = element.querySelector('[data-recent-answers]');
    if (ansEl) {
      ansEl.open = false;
      const summarySpan = ansEl.querySelector('summary > span');
      if (summarySpan) summarySpan.textContent = 'Recent answers';
      const scroll = ansEl.querySelector('[data-scroll-key="ans-scroll"]');
      if (scroll && typeof window.CESite?.nodes === 'function') {
        scroll.replaceChildren(window.CESite.nodes('<p class="dash-quiet-line">Reauthorizing…</p>'));
      }
    }
    for (const btn of element.querySelectorAll('[data-dashboard-copy]')) {
      btn.disabled = true;
      btn.setAttribute('aria-disabled', 'true');
    }
    for (const link of element.querySelectorAll('[data-identity="telegram"]')) {
      link.removeAttribute('href');
      link.setAttribute('aria-disabled', 'true');
    }
  };

  const reader = createWorkReader({
    csrf,
    isConnected: () => element.isConnected,
    onChange: (state, nowMs) => reproject(nowMs, state),
    onStatusChange: state => {
      if (lastModel && !lastModel.unavailable) updateBarStatus(state);
    },
    onPageHide: scrubPrivateDomForPageHide,
  });

  const refresh = opts => reader.refresh(opts);

  // Delegated interactions on the mounted root
  element.addEventListener('click', e => {
    const target = e.target.closest ? e.target : e.target.parentElement;
    if (!target) return;

    const rowLink = target.closest('a[href^="/#row="]');
    if (rowLink && !e.defaultPrevented && e.button === 0 && !e.metaKey && !e.ctrlKey && !e.shiftKey && !e.altKey
      && window.location.pathname === '/') {
      const nextHash = rowLink.getAttribute('href').slice(1);
      e.preventDefault();
      if (window.location.hash !== nextHash) window.location.hash = nextHash;
      else onRouteChange();
      return;
    }

    const verBtn = target.closest('[data-ver-toggle]');
    if (verBtn) {
      uiState.verPopOpen = !uiState.verPopOpen;
      const pop = element.querySelector('[data-ver-pop]');
      verBtn.setAttribute('aria-expanded', String(uiState.verPopOpen));
      if (pop) {
        pop.hidden = !uiState.verPopOpen;
        clampPopover(element);
      }
      return;
    }

    if (uiState.verPopOpen && !target.closest('[data-ver-pop]')) {
      uiState.verPopOpen = false;
      const pop = element.querySelector('[data-ver-pop]');
      const btn = element.querySelector('[data-ver-toggle]');
      if (pop) pop.hidden = true;
      if (btn) btn.setAttribute('aria-expanded', 'false');
    }

    const qhBtn = target.closest('[data-qh-toggle]');
    if (qhBtn) {
      uiState.qhOpen = !uiState.qhOpen;
      const panel = element.querySelector('[data-queue-holds]');
      if (panel) panel.hidden = !uiState.qhOpen;
      for (const b of element.querySelectorAll('[data-qh-toggle]')) {
        b.setAttribute('aria-expanded', String(uiState.qhOpen));
      }
      return;
    }

    const showBtn = target.closest('button[data-show-all="sleeping"]');
    if (showBtn && lastModel && !lastModel.unavailable) {
      uiState.showAllSleeping = !uiState.showAllSleeping;
      draw(lastModel, lastTabs);
      return;
    }

    const foldSummary = target.closest('[data-fold-board] > summary');
    if (foldSummary && !isWide()) {
      const det = foldSummary.parentElement;
      if (det) {
        const next = !det.open;
        uiState.foldNarrowOpen = next;
        uiState.foldOpen = next;
      }
      return;
    }

    // Enforce live authorization, freshness and card/bot deadlines locally on click.
    const tgLink = target.closest('.brand-btn[data-identity="telegram"]');
    if (tgLink) {
      const now = Date.now();
      const cardExpires = Number(tgLink.dataset.cardExpires || tgLink.closest('[data-card-expires]')?.dataset.cardExpires || 0);
      const botUntil = lastModel?.waiting?.telegramUntilMs;
      const expired = (cardExpires > 0 && now >= cardExpires) || (Number.isFinite(botUntil) && now >= botUntil);
      const state = reader.getState();
      if (state.authDenied || !lastModel || lastModel.actionsDisarmed || state.boardState !== 'ok' || expired) {
        e.preventDefault();
        reproject(now);
      }
      return;
    }

    const copyBtn = target.closest('[data-dashboard-copy]');
    if (copyBtn) {
      const now = Date.now();
      const cardExpires = Number(copyBtn.closest('[data-card-expires]')?.dataset.cardExpires || 0);
      const expired = cardExpires > 0 && now >= cardExpires;
      const state = reader.getState();
      if (copyBtn.disabled || state.authDenied || !lastModel || lastModel.actionsDisarmed || state.boardState !== 'ok' || expired) {
        e.preventDefault();
        reproject(now);
        return;
      }
      const box = copyBtn.closest('[data-part]');
      if (box?.dataset.typedWord === '1') return;
      const source = box?.querySelector('[data-dashboard-copy-text]');
      const text = source?.textContent || '';
      if (!text) return;
      const statusEl = element.querySelector('[data-copy-status]');
      const finish = ok => showCopyFeedback(copyBtn, ok, { statusEl, sourceEl: source });
      if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
        navigator.clipboard.writeText(text).then(() => finish(true), () => finish(false));
      } else {
        finish(false);
      }
    }
  });

  element.addEventListener('toggle', e => {
    const det = e.target;
    if (!det || det.tagName !== 'DETAILS') return;
    if (det.hasAttribute('data-recent-answers')) {
      uiState.recentAnswersOpen = det.open;
      syncWaitingCap(element);
    } else if (det.classList.contains('ship-nums')) {
      uiState.shipNumsOpen = det.open;
    } else if (det.hasAttribute('data-fold-board')) {
      if (det.dataset.foldSync === String(det.open)) {
        delete det.dataset.foldSync;
        return;
      }
      delete det.dataset.foldSync;
      if (!isWide()) {
        uiState.foldNarrowOpen = det.open;
        uiState.foldOpen = det.open;
      } else if (!det.open) {
        det.dataset.foldSync = 'true';
        det.open = true;
      }
    }
  }, true);

  element.addEventListener('keydown', e => {
    if (e.key === 'Escape' && uiState.verPopOpen) {
      uiState.verPopOpen = false;
      const pop = element.querySelector('[data-ver-pop]');
      const btn = element.querySelector('[data-ver-toggle]');
      if (pop) pop.hidden = true;
      if (btn) {
        btn.setAttribute('aria-expanded', 'false');
        btn.focus({ preventScroll: true });
      }
    }
  });

  if (page && !page.dataset.dashTopBarWired) {
    page.dataset.dashTopBarWired = '1';
    page.addEventListener('click', e => {
      if (!element.isConnected) return;
      const target = e.target.closest ? e.target : e.target.parentElement;
      if (!target) return;
      const placeToggle = target.closest('.utb [data-place-toggle]');
      if (placeToggle && placeToggle.closest('.page') === page) {
        togglePlaceMenu(page);
        return;
      }
      const inboxToggle = target.closest('.utb [data-inbox-toggle]');
      if (inboxToggle && inboxToggle.closest('.page') === page) {
        if (!closeTopBarInbox(page, { restoreFocus: true })) {
          const mode = !lastModel ? 'loading'
            : lastModel.authDenied ? 'denied'
              : lastModel.unavailable ? 'unavailable' : 'ready';
          openTopBarInbox(page, mode === 'ready' ? lastModel.inbox : { cards: [], posts: [] }, { mode });
        }
        return;
      }
      const inboxRowLink = target.closest('.utb [data-inbox] a[href^="/#row="]');
      if (inboxRowLink && inboxRowLink.closest('.page') === page
        && !e.defaultPrevented && e.button === 0 && !e.metaKey && !e.ctrlKey && !e.shiftKey && !e.altKey
        && window.location.pathname === '/') {
        const nextHash = inboxRowLink.getAttribute('href').slice(1);
        e.preventDefault();
        closeTopBarInbox(page);
        if (window.location.hash !== nextHash) window.location.hash = nextHash;
        else onRouteChange();
        return;
      }
      if (!target.closest('.utb')) {
        closeTopBarInbox(page);
        closePlaceMenu(page);
      } else if (!target.closest('.utb-place-wrap')) {
        closePlaceMenu(page);
      }
    });
    page.addEventListener('keydown', e => {
      if (!element.isConnected || e.key !== 'Escape') return;
      const target = e.target.closest ? e.target : e.target.parentElement;
      if (target?.closest('.utb-place-wrap') && closePlaceMenu(page, { restoreFocus: true })) {
        e.stopPropagation();
        return;
      }
      if (target?.closest('.utb') && closeTopBarInbox(page, { restoreFocus: true })) {
        e.stopPropagation();
      }
    });
  }

  const onRouteChange = () => {
    if (!element.isConnected) return;
    rowId = readRowHash();
    pendingRowReveal = Boolean(rowId);
    closeTopBarInbox(page);
    if (lastModel && !lastModel.unavailable) {
      const matched = applyRowSelection({ reveal: pendingRowReveal });
      if (matched) pendingRowReveal = false;
    }
  };
  window.addEventListener('hashchange', onRouteChange);
  window.addEventListener('popstate', onRouteChange);

  const onPageHide = () => {
    if (!element.isConnected) return;
    if (sawFreshBoard) writeLastLookedMs(Date.now());
    reader.evictForPageHide();
  };
  const onPageShow = event => {
    if (!element.isConnected) return;
    reader.handlePageShow(event);
  };
  window.addEventListener('pagehide', onPageHide);
  window.addEventListener('pageshow', onPageShow);

  if (typeof ResizeObserver === 'function') {
    const ro = new ResizeObserver(() => {
      if (!element.isConnected) {
        ro.disconnect();
        return;
      }
      syncWaitingCap(element);
      clampPopover(element);
      const wantOpen = isWide() || uiState.foldNarrowOpen;
      if (uiState.foldOpen !== wantOpen) {
        uiState.foldOpen = wantOpen;
        const fold = element.querySelector('[data-fold-board]');
        if (fold && fold.open !== wantOpen) {
          fold.dataset.foldSync = String(wantOpen);
          fold.open = wantOpen;
        }
      }
      if (isWide()) closePlaceMenu(page);
    });
    ro.observe(vp);
  }

  const timer = setInterval(() => {
    if (!element.isConnected) {
      clearInterval(timer);
      clearExpiryTimer();
      reader.dispose();
      window.removeEventListener('hashchange', onRouteChange);
      window.removeEventListener('popstate', onRouteChange);
      window.removeEventListener('pagehide', onPageHide);
      window.removeEventListener('pageshow', onPageShow);
      return;
    }
    if (!document.hidden && !reader.isAuthDenied()) refresh();
  }, REFRESH_MS);

  return refresh();
}

// Register with CESite before DOMContentLoaded (S0 ef6987f contract).
if (typeof window !== 'undefined' && window.CESite && typeof window.CESite.mount === 'function') {
  window.CESite.mount('dashboard', mountDashboard);
}
