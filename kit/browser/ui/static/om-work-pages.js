// Shared UI chrome and carried v3.2.4 helpers for Releases (/releases) and Steps (/steps, /steps/<id>) (#790).
// Uses om-work-read.js for all guarded reads, refusal rules, and validators.
// Zero banned HTML sinks; markup becomes DOM nodes only through CESite.nodes().

import {
  MAX_ROWS,
  MAX_SHORT,
  MAX_TEXT,
  RECENT_ANSWERS_LIMIT,
  STEP_ID_RE,
  STEP_TIMESTAMP_RE,
  TYPED_WORDS,
  buildInstallSeries,
  chinaClock,
  chinaWhen,
  cleanText,
  extractUsageSummary,
  formatDuration,
  isObj,
  parseMs,
  plural,
  safeLocalHref,
  stableFocusKey,
  validateInboxPosts,
  validateOwnerCards,
  validateRecentAnswers,
  validateTypedParts,
  zoneLabel,
} from './om-work-read.js';

const PLACE_LINKS = Object.freeze([
  ['work', 'Work', 'work-opt1', '/'],
  ['browser', 'Browser', 'globe', '/browser'],
  ['phone', 'Phone', 'phone', '/phone'],
]);

const ROLE_GLYPHS = Object.freeze([
  [/^director\b/i, '★', 'the Director'],
  [/^coordinator\b/i, '◎', 'the Coordinator'],
  [/^analyst\b/i, '△', 'the Analyst'],
  [/^builder\b/i, '⚒', 'the Builder'],
  [/^scout\b/i, '⌕', 'the Scout'],
  [/^reviewer\b/i, '✎', 'the Reviewer'],
  [/^lead\b/i, '▤', 'the Lead'],
]);

const STUCK_STAGES = Object.freeze(['queued', 'working', 'in review', 'awaiting publication']);
const STUCK_STAGE_CLS = Object.freeze({
  queued: 'queued',
  working: 'working',
  'in review': 'review',
  'awaiting publication': 'delivered',
});
const STUCK_VERDICTS = new Set(['PASS', 'FAIL', 'running']);
const WORKING_AGENT_STATUSES = new Set(['working', 'silent']);
const EXCLUDED_WORKING_ROLES = new Set(['concierge']);

export function isCountedWorkingAgent(row) {
  if (!isObj(row)) return false;
  if (row.placeholder === true || row.seat_absence?.absent === true) return false;
  if (typeof row.connected === 'string' && row.connected.trim().toLowerCase() === 'no') return false;
  const role = typeof row.role === 'string' ? row.role.trim().toLowerCase() : '';
  if (role && EXCLUDED_WORKING_ROLES.has(role)) return false;
  const raw = typeof row.status === 'string' ? row.status
    : (row.status === undefined && typeof row.state === 'string' ? row.state : '');
  const st = raw.trim().toLowerCase();
  return WORKING_AGENT_STATUSES.has(st);
}

export function countWorkingAgents(rows) {
  if (!Array.isArray(rows)) return 0;
  const seenHandles = new Set();
  const seenNodes = new Set();
  const seenDispatches = new Set();
  let count = 0;
  for (const row of rows) {
    if (!isCountedWorkingAgent(row)) continue;
    const handle = typeof row.handle === 'string' ? row.handle.trim()
      : (typeof row.terminal === 'string' ? row.terminal.trim() : '');
    const node = typeof row.node === 'string' ? row.node.trim()
      : (typeof row.id === 'string' ? row.id.trim() : '');
    const dispatch = typeof row.dispatch_id === 'string' ? row.dispatch_id.trim()
      : (typeof row.route_dispatch_id === 'string' ? row.route_dispatch_id.trim() : '');
    if ((handle && seenHandles.has(handle))
        || (node && seenNodes.has(node))
        || (dispatch && seenDispatches.has(dispatch))) {
      continue;
    }
    if (handle) seenHandles.add(handle);
    if (node) seenNodes.add(node);
    if (dispatch) seenDispatches.add(dispatch);
    count++;
  }
  return count;
}

const ui = () => globalThis.CEUI;

// ---- role marks & typed parts (v3.2.4 D47) ----

export function roleGlyph(name) {
  const s = cleanText(name, MAX_SHORT);
  if (!s) return '';
  for (const [re, glyph] of ROLE_GLYPHS) {
    if (re.test(s)) return glyph;
  }
  return '';
}

export function formatAskedBy(from) {
  const raw = cleanText(from, MAX_SHORT);
  if (!raw) return '';
  if (/^[★◎⚒⌕△✎▤]\s/.test(raw)) return `Asked by ${raw}`;
  const glyph = roleGlyph(raw);
  return glyph ? `Asked by ${glyph} ${raw}` : `Asked by ${raw}`;
}

export function promptTargetInfo(to) {
  const raw = cleanText(to, 200);
  const leading = /^([★◎⚒⌕✎▤])\s+(.+)$/.exec(raw);
  const text = leading ? leading[2] : raw;
  const glyph = leading ? leading[1] : roleGlyph(text);
  let toLabel = text;
  for (const [re, , friendly] of ROLE_GLYPHS) {
    if (re.test(text) && (text.includes('·') || text.includes('tab'))) {
      toLabel = friendly;
      break;
    }
  }
  return { glyph, text, toLabel };
}

export function typedWordOf(part) {
  if (!isObj(part) || typeof part.text !== 'string') return '';
  if (part.kind === 'instruction') {
    const match = /^Then type ([A-Z][A-Z0-9_]*)$/.exec(part.text.trim());
    return match ? match[1] : '';
  }
  if (part.kind === 'command') {
    const word = part.text.trim();
    return TYPED_WORDS.has(word) ? word : '';
  }
  return '';
}

export function partCounts(parts) {
  if (!Array.isArray(parts) || !parts.length) return '';
  const counts = { instruction: 0, command: 0, prompt: 0 };
  for (const p of parts) {
    if (!isObj(p)) continue;
    if (p.kind === 'instruction' || typedWordOf(p)) counts.instruction++;
    else if (p.kind === 'command') counts.command++;
    else if (p.kind === 'prompt') counts.prompt++;
  }
  return ['instruction', 'command', 'prompt']
    .filter(k => counts[k] > 0)
    .map(k => plural(counts[k], k))
    .join(', ');
}

export function renderStepParts(parts, { focusPrefix = '', disarmed = false, hideCopy = false } = {}) {
  const C = ui();
  const validated = Array.isArray(parts) && parts.length === 0 ? [] : validateTypedParts(parts);
  if (!validated || !validated.length) return '';
  const disAttr = disarmed ? ' disabled aria-disabled="true"' : '';
  return `<div class="part-list">${validated.map((p, idx) => {
    const focusAttr = focusPrefix ? ` data-focus-id="${C.esc(`${focusPrefix}:copy:${idx}`)}"` : '';
    const typed = typedWordOf(p);
    if (typed) {
      return `<div class="part-inst" data-part="instruction" data-typed-word><span class="part-eyebrow">Instruction · read and do</span><div class="typed-word-callout"><span>Then type this word yourself (never pre-filled, never copied)</span><kbd class="typed-w">${C.esc(typed)}</kbd></div></div>`;
    }
    if (p.kind === 'instruction') {
      const lines = p.text.split('\n').map(s => s.trim()).filter(Boolean);
      const body = lines.length > 1
        ? `<ol>${lines.map(s => `<li><span>${C.esc(s)}</span></li>`).join('')}</ol>`
        : `<p>${C.esc(p.text)}</p>`;
      return `<div class="part-inst" data-part="instruction"><span class="part-eyebrow">Instruction · read and do</span>${body}</div>`;
    }
    if (p.kind === 'command') {
      const btnHtml = hideCopy ? '' : `<button type="button" class="btn sm" data-step-copy${focusAttr} aria-label="${C.esc('Copy command: ' + p.text)}"${disAttr}>${C.ic('copy', 'ic-xs')}<span data-copy-lbl>Copy command</span></button>`;
      return `<div class="part-cmd" data-part="command">
        <div class="part-cmd-hd"><span class="part-eyebrow">${C.ic('term', 'ic-xs')}Command</span><span class="part-cmd-where">where: <b>${C.esc(p.where)}</b></span></div>
        <div class="part-cmd-box"><code class="part-cmd-code" data-step-copy-text>${C.esc(p.text)}</code>${btnHtml}</div>
      </div>`;
    }
    if (p.kind === 'prompt') {
      const { glyph, text, toLabel } = promptTargetInfo(p.to);
      const glyphHtml = glyph ? `${C.rm(glyph)} ` : '';
      const btnHtml = hideCopy ? '' : `<button type="button" class="btn sm part-prompt-copy" data-step-copy${focusAttr} aria-label="${C.esc('Copy prompt for ' + text)}"${disAttr}>${C.ic('copy', 'ic-xs')}<span data-copy-lbl>${C.esc('Copy prompt · for ' + toLabel)}</span></button>`;
      return `<blockquote class="part-prompt" data-part="prompt">
        <div class="part-prompt-hd"><span class="part-eyebrow">Prompt · paste to an agent</span><span class="part-prompt-to">${glyphHtml}${C.esc(text)}</span></div>
        <p class="part-prompt-prose" data-step-copy-text>${C.esc(p.text)}</p>
        ${btnHtml}</blockquote>`;
    }
    return '';
  }).join('')}</div>`;
}

// ---- Board extraction shared by Releases and Steps ----

export function extractBoardWorkState(boardPayload, answersPayload, nowMs, {
  authDenied = false,
  readFailed = false,
  answersFailed = false,
  answersPending = false,
} = {}) {
  const hasBoard = !authDenied && isObj(boardPayload) && (isObj(boardPayload.board) || Array.isArray(boardPayload.work));
  if (!hasBoard) {
    return {
      unavailable: true,
      authDenied,
      readFailed: true,
      current: false,
      snapshotFresh: false,
      actionsDisarmed: true,
      hasAgents: false,
      workingAgents: 0,
      tabs: {},
      inbox: { cards: [], posts: [], coverage: 'unavailable', notice: authDenied ? 'Session authorization required.' : 'Needs you unavailable.' },
      cards: { cards: [], failed: [], notice: '', telegram: '', telegramUntilMs: null, complete: false, coverage: 'unavailable' },
      recentAnswers: {
        rows: [], total: 0,
        notice: authDenied ? 'Session authorization required.' : 'Recent answers unavailable.',
        proofs: new Set(), coverage: 'unavailable', authorized: false,
      },
      openSteps: [],
      cachedOpenSteps: [],
      waitingSteps: [],
      settledSteps: [],
      allStepsById: new Map(),
      build: {},
      board: null,
    };
  }

  const board = isObj(boardPayload.board) ? boardPayload.board : boardPayload;
  const build = Array.isArray(board.build) && isObj(board.build[0]) ? board.build[0] : isObj(board.build) ? board.build : {};
  const snapshotFresh = (boardPayload.snapshot === undefined || boardPayload.snapshot === 'fresh') && build.stale !== true;
  const current = snapshotFresh && !readFailed;
  const actionsDisarmed = !current || answersPending || authDenied;

  const rawWorkAll = Array.isArray(board.work) ? board.work.filter(isObj) : [];
  const rawWork = rawWorkAll.filter(r => !/^(page-)?gap:/.test(typeof r.id === 'string' ? r.id.trim() : '')).slice(0, MAX_ROWS);
  const rawAgents = Array.isArray(board.agents) ? board.agents.filter(isObj).slice(0, MAX_ROWS) : [];
  const rawSteps = Array.isArray(board.steps) ? board.steps.filter(isObj).slice(0, MAX_ROWS) : [];

  const knownWorkIds = new Set(rawWork.map(r => cleanText(r.id, MAX_SHORT)).filter(Boolean));
  const nowSec = Math.floor(nowMs / 1000);

  // Validated owner cards via shared Dashboard validator (keeps coverage, expiry, telegram_until, proof).
  const cards = validateOwnerCards(build.needs_you, current, nowSec, knownWorkIds, build.telegram_until);
  const projectedCardCount = cards.cards.length;
  const recentAnswers = answersPending
    ? { rows: [], total: 0, notice: 'Reauthorizing…', proofs: new Set(), coverage: 'unavailable', authorized: false }
    : validateRecentAnswers(answersPayload, nowMs);
  if (!answersPending && answersFailed && !recentAnswers.notice) {
    recentAnswers.notice = recentAnswers.rows.length
      ? 'Recent answers refresh failed; showing the last read.'
      : 'Recent answers unavailable.';
  }
  cards.cards = cards.cards.filter(card => !card.proof || !recentAnswers.proofs.has(card.proof));

  // Validated steps: ready open steps come ONLY from a current observation; retained open steps stay readable in cachedOpenSteps.
  const openSteps = [];
  const cachedOpenSteps = [];
  const waitingSteps = [];
  const settledSteps = [];
  const allStepsById = new Map();
  for (const step of rawSteps) {
    const id = cleanText(step.id, 64);
    const title = cleanText(step.title, MAX_TEXT);
    const status = typeof step.status === 'string' ? step.status : '';
    if (!id || !STEP_ID_RE.test(id) || !title || !['open', 'done', 'dropped'].includes(status)) continue;
    const isOpen = status === 'open';
    const rawParts = step.parts;
    let parts = [];
    if (isOpen) {
      const validated = validateTypedParts(rawParts, { required: true });
      if (validated === null) continue;
      parts = validated;
    } else if (Array.isArray(rawParts) && rawParts.length > 0) {
      const validated = validateTypedParts(rawParts, { required: false });
      if (validated === null) continue;
      parts = validated;
    }
    const createdMs = typeof step.created === 'string' && STEP_TIMESTAMP_RE.test(step.created) ? parseMs(step.created) : NaN;
    const updatedMs = typeof step._updated === 'string' && STEP_TIMESTAMP_RE.test(step._updated) ? parseMs(step._updated) : parseMs(step._updated);
    const blocker = cleanText(step.blocker, MAX_TEXT);
    const entry = {
      id,
      title,
      status,
      from: cleanText(step.from, MAX_SHORT),
      why: cleanText(step.why, MAX_TEXT),
      notes: cleanText(step.notes, MAX_TEXT),
      blocker,
      createdMs,
      updatedMs,
      parts,
    };
    if (allStepsById.has(id)) continue;
    allStepsById.set(id, entry);
    if (isOpen && !blocker) {
      if (current) openSteps.push(entry);
      else cachedOpenSteps.push(entry);
    } else if (isOpen && blocker) waitingSteps.push(entry);
    else settledSteps.push(entry);
  }
  openSteps.sort((a, b) => (a.createdMs || Infinity) - (b.createdMs || Infinity));
  cachedOpenSteps.sort((a, b) => (a.createdMs || Infinity) - (b.createdMs || Infinity));
  waitingSteps.sort((a, b) => (a.createdMs || Infinity) - (b.createdMs || Infinity));
  settledSteps.sort((a, b) => (b.updatedMs || 0) - (a.updatedMs || 0));

  // Only uniquely identified cards get a card-specific link.
  const inboxCards = [];
  if (current) {
    const waitingOrder = [
      ...cards.cards.map(c => ({ kind: 'card', sortMs: c.openedAtMs, data: c })),
      ...openSteps.map(s => ({ kind: 'step', sortMs: Number.isFinite(s.createdMs) ? s.createdMs : Infinity, data: s })),
    ].sort((a, b) => a.sortMs - b.sortMs);
    for (const entry of waitingOrder) {
      if (entry.kind === 'card') {
        const c = entry.data;
        const age = formatDuration(Math.max(0, nowMs - c.openedAtMs)) || chinaWhen(c.openedAtMs, nowMs);
        const note = c.expiresAtMs ? `expires ${chinaWhen(c.expiresAtMs, nowMs)}` : '';
        inboxCards.push({
          ...(c.slug ? { key: `card:${c.slug}` } : {}),
          kind: c.isSignin ? 'GitHub sign-in' : 'Telegram card',
          icon: c.isSignin ? 'github' : 'send',
          brand: c.isSignin ? 'github' : 'telegram',
          plan: c.isSignin ? (c.meta || 'Passwords') : (c.from || 'OS'),
          title: c.title,
          age,
          href: c.isSignin ? c.href : (c.slug ? `/steps/${c.slug}` : '/steps'),
          ...(note ? { note } : {}),
        });
      } else if (entry.kind === 'step') {
        const s = entry.data;
        inboxCards.push({
          key: `step:${s.id}`,
          kind: 'Owner step',
          icon: 'steps',
          plan: s.from || 'OS',
          title: s.title,
          age: Number.isFinite(s.createdMs) ? formatDuration(Math.max(0, nowMs - s.createdMs)) : '',
          href: `/steps/${encodeURIComponent(s.id)}`,
        });
      }
    }
  }
  const inboxPosts = current
    ? validateInboxPosts(build.needs_you?.posts, Math.max(0, 300 - inboxCards.length))
      .map(p => ({ ...p, key: `post:${p.href}` }))
    : [];
  const inboxCoverage = current ? cards.coverage : 'unavailable';
  const inboxNotice = current
    ? cards.notice
    : (readFailed
      ? 'Refresh failed; current Needs you items are unavailable.'
      : 'Workboard snapshot is stale; current Needs you items are unavailable.');
  const inbox = {
    cards: inboxCards,
    posts: inboxPosts,
    coverage: inboxCoverage,
    notice: inboxNotice,
  };

  // Compute Work tab counts strictly from the current observation (no stale counts or highlights after refresh failure).
  const hasAgents = Array.isArray(board.agents);
  const workingAgents = countWorkingAgents(rawAgents);
  const workingWork = rawWork.filter(r => {
    const st = typeof r.status === 'string' ? r.status.trim().toLowerCase() : '';
    return st === 'working' || (!st && r.stage === 'working');
  }).length;
  const installs = buildInstallSeries(build, nowMs);
  const releases = !installs.todayKnown
    ? undefined
    : (installs.todayLowerBound ? `${installs.today}+` : installs.today);
  const steps = projectedCardCount + openSteps.length;
  const stepsComplete = cards.complete && Array.isArray(board.steps) && board.steps.length <= MAX_ROWS;
  const usage = extractUsageSummary(build.usage, current, nowMs);
  const count = value => Number.isSafeInteger(value) && value >= 0 ? value : undefined;

  return {
    unavailable: false,
    authDenied: false,
    readFailed,
    current,
    snapshotFresh,
    actionsDisarmed,
    hasAgents,
    workingAgents,
    tabs: current ? {
      work: Array.isArray(board.work) ? workingWork : undefined,
      agents: hasAgents ? String(workingAgents) : undefined,
      releases,
      steps: stepsComplete ? steps : (steps ? `${steps}+` : undefined),
      usage,
      system: count(build.system_count),
      previews: count(build.previews_count),
    } : {},
    inbox,
    cards,
    recentAnswers,
    openSteps,
    cachedOpenSteps,
    waitingSteps,
    settledSteps,
    allStepsById,
    build,
    board,
  };
}

// ---- Optional X4 "Where work gets stuck" / "This task so far" (absent live when build.stuck is absent) ----

function fmtMin(m) {
  const n = Math.max(0, Math.round(m));
  return n >= 60 ? `${Math.floor(n / 60)}h ${String(n % 60).padStart(2, '0')}m` : `${n}m`;
}

export function validateStuckTasks(raw) {
  const list = Array.isArray(raw) ? raw : isObj(raw) && Array.isArray(raw.tasks) ? raw.tasks : null;
  if (!list || list.length === 0) return null;
  const out = [];
  for (const item of list.slice(0, 50)) {
    if (!isObj(item)) continue;
    const slug = cleanText(item.slug, 64);
    const id = cleanText(item.id, 120);
    if (!slug || !STEP_ID_RE.test(slug) || !id) continue;
    if (!Array.isArray(item.segs) || !item.segs.length) continue;
    const segs = [];
    for (const seg of item.segs.slice(0, 32)) {
      if (!Array.isArray(seg) || seg.length !== 2) continue;
      const [stage, mins] = seg;
      if (!STUCK_STAGES.includes(stage) || typeof mins !== 'number' || !Number.isFinite(mins) || mins <= 0 || mins > 100_000) continue;
      segs.push([stage, mins]);
    }
    if (!segs.length) continue;
    const rounds = [];
    if (Array.isArray(item.rounds)) {
      for (const r of item.rounds.slice(0, 32)) {
        if (!isObj(r) || !STUCK_VERDICTS.has(r.v)) continue;
        rounds.push({ v: r.v });
      }
    }
    const by = Object.fromEntries(STUCK_STAGES.map(k => [k, 0]));
    for (const [k, m] of segs) by[k] += m;
    const total = segs.reduce((a, x) => a + x[1], 0);
    const slow = STUCK_STAGES.reduce((a, k) => (by[k] > by[a] ? k : a), STUCK_STAGES[0]);
    const failed = rounds.filter(r => r.v === 'FAIL').length;
    out.push({ slug, id, segs, rounds, by, total, slow, failed });
  }
  if (!out.length) return null;
  out.sort((a, b) => b.failed - a.failed || b.total - a.total);
  return out;
}

function renderStuckBar(t) {
  const C = ui();
  let x = 0;
  const label = t.segs.map(([k, m]) => `${k} ${fmtMin(m)}`).join(', ');
  const parts = t.segs.map(([k, m]) => {
    const l = (x / t.total) * 100;
    x += m;
    const w = (m / t.total) * 100;
    return `<span class="tl-seg k-${C.esc(STUCK_STAGE_CLS[k])}" style="left:${l.toFixed(2)}%;width:${w.toFixed(2)}%" data-tip="${C.esc(`${k} ${fmtMin(m)}`)}"></span>`;
  }).join('');
  return `<span class="tl-track sk-bar" role="img" tabindex="0" aria-label="${C.esc(label)}" data-tip="${C.esc(label)}">${parts}</span>`;
}

function renderStuckRounds(t) {
  const C = ui();
  const n = t.rounds.length;
  if (!n) return `<span class="t-m">no review yet</span>`;
  if (t.failed >= 2) return `<span class="st" data-two-fail>${C.sg('warn')}<span>${t.failed} reviews failed</span></span>`;
  if (t.failed) return `<span>round ${n} · ${t.failed} failed</span>`;
  return `<span>${t.rounds[n - 1].v === 'running' ? `round ${n}` : `${n} ${n === 1 ? 'round' : 'rounds'}`}</span>`;
}

function renderStageKey() {
  const C = ui();
  return STUCK_STAGES.map(k => `<span class="tl-key"><i class="tl-seg k-${C.esc(STUCK_STAGE_CLS[k])}"></i>${C.esc(k)}</span>`).join('');
}

export function renderStuckPanel(tasks, { note = '' } = {}) {
  if (!tasks || !tasks.length) return '';
  const C = ui();
  const rows = tasks.map(t => `<div class="sk-row" role="row" data-stuck-row="${C.esc(t.slug)}">
    <span class="sk-t" role="cell"><a href="${C.url('/steps/' + encodeURIComponent(t.slug))}">${C.iss(t.id)}</a></span>
    <span class="sk-r" role="cell">${renderStuckRounds(t)}</span>
    <span class="sk-b" role="cell">${renderStuckBar(t)}</span>
    <span class="sk-s" role="cell"><span class="sk-lbl">slowest: </span><b>${C.esc(t.slow)}</b> ${C.esc(fmtMin(t.by[t.slow]))}</span>
    <span class="sk-n num" role="cell">${C.esc(fmtMin(t.total))}</span>
  </div>`).join('');
  return `<section class="panel stuck" id="stuck" data-stuck aria-label="Where work gets stuck">
    <div class="panel-hd"><span class="hd-l">Where work gets stuck <span class="hd-n">${tasks.length} in flight today</span></span><span class="hd-r">${renderStageKey()}</span></div>
    <div class="sk-list" role="table" aria-label="Review rounds and time per stage, per task"><div class="sk-row sk-head" role="row"><span role="columnheader">Task</span><span role="columnheader">Reviews</span><span role="columnheader">Time per stage</span><span role="columnheader">Slowest stage</span><span role="columnheader" class="num">Total</span></div>
    ${rows}</div>
    <div class="panel-foot"><span>${note ? `${C.esc(note)} ` : ''}Two failed reviews is the limit: after that the next step is the smallest change, or ${C.esc(C.deployment?.owner || 'owner')} decides.</span></div>
  </section>`;
}

export function renderTaskBrief(task) {
  if (!task) return '';
  const C = ui();
  return `<section class="panel" data-task-brief aria-label="This task so far">
    <div class="panel-hd"><span class="hd-l">This task so far <span class="hd-n">${C.esc(fmtMin(task.total))}</span></span><span class="hd-r"><a href="${C.url('/steps/' + encodeURIComponent(task.slug))}">Task page ›</a></span></div>
    <div class="panel-body"><div class="sk-brief"><span>${renderStuckRounds(task)}</span><span><b>${C.esc(task.slow)}</b> ${C.esc(fmtMin(task.by[task.slow]))} · slowest stage</span></div>${renderStuckBar(task)}<div class="sk-key">${renderStageKey()}</div></div>
  </section>`;
}

// ---- Task page /steps/<task> and live "Where work gets stuck" rows from the Workboard timeline (#855) ----
// Sources, read-only: the work row and build.timeline.work[<that row's exact id>] (Pod assignment chronology and the
// proved state segments of today in the deployment zone).

const ISSUE_ROW_ID_RE = /^([A-Za-z0-9_.-]{1,100})#([1-9][0-9]{0,6})$/;
const TASK_REPO_SLUG_RE = /^[a-z0-9][a-z0-9_.-]{0,55}$/;
export const TASK_SLUG_RE = /^(?:([a-z0-9][a-z0-9_.-]{0,55})\.)?([1-9][0-9]{0,6})$/;
const ROUND_ASSIGNMENT_RE = /^a[1-9][0-9]*$/;
const WORK_OMITTED_GAP_RE = /^Board(?: page)?: \d+ work omitted to fit the reply$/;
const TASK_SEGMENT_STAGES = Object.freeze({ queued: 'queued', working: 'working', 'in-review': 'in review', 'on-train': 'awaiting publication' });
const TASK_OTHER_WORDS = Object.freeze({ 'cancel-requested': 'cancel requested' });
function ownerName() {
  return globalThis.window?.CEUI?.deployment?.owner || 'owner';
}
function taskOtherWord(state) {
  if (state === 'needs-you') return `waiting on ${ownerName()}`;
  return TASK_OTHER_WORDS[state] || state.replaceAll('-', ' ');
}
const TASK_SEG_SPAN_MS = 2 * 86_400_000;
const TASK_ROW_STATUS = new Map(Object.entries({
  'waiting on you': 'you', 'needs you': 'you', 'needs-you': 'you',
  'in review': 'review', 'in-review': 'review', review: 'review',
  working: 'working', blocked: 'blocked', failed: 'failed', interrupted: 'failed',
  silent: 'silent', paused: 'paused', delivered: 'delivered', cleaned: 'cleaned',
  queued: 'queued', open: 'open', done: 'done', idle: 'idle', waiting: 'waiting',
  unknown: 'unknown', notice: 'notice', superseded: 'superseded',
}));
const TASK_ROW_STAGE = new Map(Object.entries({
  working: 'working', paused: 'paused', idle: 'idle', done: 'done',
  next: 'queued', backlog: 'open', you: 'you', rejected: 'rejected',
}));

// The Dashboard's row state rule (om-dashboard.js workState, uiTone, stateWord), kept identical.
function taskRowState(row) {
  const rawStatus = typeof row.status === 'string' ? row.status.trim().toLowerCase() : '';
  const status = rawStatus ? TASK_ROW_STATUS.get(rawStatus) : '';
  if (status === 'unknown') return 'unknown';
  if (status === 'working' && (row.report_state === 'delivered' || row.report_state === 'failed')
    && parseMs(row.report_at) >= (parseMs(row.work_at) || 0)) {
    return row.report_state;
  }
  if (status) return status;
  const stage = typeof row.stage === 'string' ? TASK_ROW_STAGE.get(row.stage) : '';
  return stage || 'unknown';
}

function taskRowTone(state) {
  if (state === 'review') return 'review';
  if (state === 'working') return 'working';
  if (state === 'delivered' || state === 'cleaned' || state === 'done') return 'ok';
  if (state === 'failed' || state === 'blocked') return 'danger';
  if (state === 'you' || state === 'silent') return 'warn';
  if (state === 'queued' || state === 'waiting') return 'queued';
  return 'neutral';
}

function taskRowWord(state) {
  if (state === 'review') return 'in review';
  if (state === 'you') return `waiting on ${ownerName()}`;
  if (state === 'done' || state === 'superseded') return 'closed';
  return state || 'unknown';
}

function taskLabel(row, number) {
  const head = cleanText(row.head || row.item || row.title, MAX_TEXT);
  const num = `#${number}`;
  if (head && !head.startsWith(num)) return `${num} (${head})`;
  return head || num;
}

function projectTaskSegments(entry, nowMs) {
  const out = { status: 'none', segs: [], other: [], beforeDay: false, sinceMs: NaN };
  if (entry === undefined) return { ...out, status: 'missing' };
  if (!isObj(entry) || entry.segments_unavailable === true) return { ...out, status: 'unavailable' };
  if (!Object.hasOwn(entry, 'segments')) return out;
  if (!Array.isArray(entry.segments) || entry.segments.length > 256) return { ...out, status: 'unavailable' };
  const parsed = [];
  for (const seg of entry.segments) {
    const startMs = isObj(seg) ? parseMs(seg.start_at) : NaN;
    const endMs = isObj(seg) ? parseMs(seg.end_at) : NaN;
    const state = isObj(seg) && typeof seg.state === 'string' ? seg.state : '';
    if (!Number.isFinite(startMs) || !Number.isFinite(endMs) || endMs <= startMs
        || endMs - startMs > TASK_SEG_SPAN_MS || !/^[a-z][a-z-]{0,31}$/.test(state)) {
      return { ...out, status: 'unavailable' };
    }
    parsed.push({ startMs, endMs, state, open: seg.open_ended === true, beforeDay: seg.started_before_day === true });
  }
  parsed.sort((a, b) => a.startMs - b.startMs);
  for (let i = 1; i < parsed.length; i++) {
    if (parsed[i].startMs < parsed[i - 1].endMs) return { ...out, status: 'unavailable' };
  }
  if (parsed.length && parsed[parsed.length - 1].endMs > nowMs + 5 * 60_000) return { ...out, status: 'unavailable' };
  const groups = [];
  const other = new Map();
  for (const seg of parsed) {
    const stage = TASK_SEGMENT_STAGES[seg.state] || '';
    const last = groups[groups.length - 1];
    if (stage && last && last.stage === stage && last.endMs === seg.startMs) {
      last.endMs = seg.endMs;
      last.open = seg.open;
    } else if (stage) {
      groups.push({ stage, startMs: seg.startMs, endMs: seg.endMs, open: seg.open, beforeDay: seg.beforeDay });
    } else {
      const word = taskOtherWord(seg.state);
      other.set(word, (other.get(word) || 0) + (seg.endMs - seg.startMs));
    }
  }
  const lastRaw = parsed[parsed.length - 1];
  const lastGroup = groups[groups.length - 1];
  return {
    status: 'ok',
    segs: groups.map(g => [g.stage, (g.endMs - g.startMs) / 60_000]),
    other: [...other.entries()].map(([word, ms]) => [word, ms / 60_000]),
    beforeDay: parsed.some(seg => seg.beforeDay),
    sinceMs: lastRaw?.open && lastGroup?.open && lastGroup.endMs === lastRaw.endMs && !lastGroup.beforeDay
      ? lastGroup.startMs : NaN,
  };
}

function projectTaskRounds(entry, nowMs) {
  if (!isObj(entry)) return { status: entry === undefined ? 'missing' : 'unavailable', rounds: [], partial: false };
  if (Object.hasOwn(entry, 'assignments') && !Array.isArray(entry.assignments)) {
    return { status: 'unavailable', rounds: [], partial: false };
  }
  const raw = Array.isArray(entry.assignments) ? entry.assignments.slice(0, 64) : [];
  let partial = (Number.isSafeInteger(entry.omitted_assignments) && entry.omitted_assignments > 0)
    || (Array.isArray(entry.assignments) && entry.assignments.length > 64);
  const rounds = [];
  for (const a of raw) {
    if (!isObj(a) || a.role !== 'review') continue;
    const dispatchedMs = parseMs(a.dispatched_at);
    const acceptedMs = parseMs(a.accepted_at);
    if (typeof a.assignment !== 'string' || !ROUND_ASSIGNMENT_RE.test(a.assignment) || a.state !== 'in-review'
        || typeof a.active !== 'boolean'
        || (a.active ? !Number.isFinite(dispatchedMs) || a.accepted_at != null : !Number.isFinite(acceptedMs))) {
      partial = true;
      continue;
    }
    const verdictMs = parseMs(a.verdict_at);
    const recorded = !a.active && ['pass', 'fail'].includes(a.verdict)
      && verdictMs >= acceptedMs && verdictMs <= nowMs;
    const route = a.review_route;
    const [agent, model, effort] = [route?.agent, route?.model, route?.effort].map(v => cleanText(v, 100));
    rounds.push({
      assignment: a.assignment,
      v: a.active ? 'running' : recorded ? a.verdict : 'finished',
      atMs: a.active ? dispatchedMs : recorded ? verdictMs : acceptedMs,
      sortMs: Number.isFinite(dispatchedMs) ? dispatchedMs : acceptedMs,
      route: [agent, model, effort].filter(Boolean).join('/'),
      routeLabel: [model || agent, effort].filter(Boolean).join(' · '),
      reason: recorded ? cleanText(a.review_reason, 240) : '',
      routeReason: isObj(route) ? cleanText(route.fallback_reason, 200) : '',
    });
  }
  rounds.sort((a, b) => a.sortMs - b.sortMs);
  rounds.forEach((r, i) => { r.n = i + 1; });
  return { status: 'ok', rounds, partial };
}

function taskReviewLimit(entry, build, workId, { ownerCards = [], answerProofs }) {
  const limit = entry?.review_limit;
  if (build?.stale || !Number.isSafeInteger(limit?.failed) || !Number.isSafeInteger(limit?.cap)
      || limit.cap < 1 || limit.failed < limit.cap) return null;
  const cards = Array.isArray(build?.needs_you?.cards) ? build.needs_you.cards : [];
  const bound = cards.filter(c => c?.work_id === workId && c.review_limit === true && c.not_delivered !== true);
  const answered = bound.some(c => answerProofs?.has(c.card_proof));
  const card = bound.some(c => c.card_proof
    && ownerCards.some(open => open.workId === workId && open.proof === c.card_proof));
  const next = limit.rescope_left === 1 ? 'A smaller scope is available.'
      : limit.auto_round_left === 1 ? 'One delegated round may be available.'
        : 'A decision is required for another review.';
  const decision = card ? 'A decision card is open.' : answered ? 'A decision card was answered.' : 'Card status is unverified.';
  return { failed: limit.failed, next: `${next} ${decision}` };
}

function taskCost(usage, workId, worktree, nowMs) {
  if (typeof worktree !== 'string' || !worktree.startsWith(workId.split('#')[0] + '/')) return null;
  const rows = Array.isArray(usage?.by_worktree) ? usage.by_worktree : [];
  const matches = rows.filter(row => row?.task_cost?.work_id === workId && row.worktree === worktree);
  const cost = matches.length === 1 ? matches[0].task_cost : null;
  const start = parseMs(cost?.window_start), end = parseMs(cost?.window_end);
  return start <= end && end <= nowMs && Number.isSafeInteger(cost.tokens) && cost.tokens > 0 ? cost : null;
}

function summariseTaskSegs(segs) {
  const by = Object.fromEntries(STUCK_STAGES.map(k => [k, 0]));
  for (const [k, m] of segs) by[k] += m;
  const total = segs.reduce((a, x) => a + x[1], 0);
  const slow = total > 0 ? STUCK_STAGES.reduce((a, k) => (by[k] > by[a] ? k : a), STUCK_STAGES[0]) : '';
  return { by, total, slow };
}

export function readTimelineTasks(board, build, nowMs = Date.now(), reviewCards = {}) {
  const timeline = isObj(build?.timeline) ? build.timeline : null;
  const workTimeline = timeline && timeline.work_unavailable !== true && isObj(timeline.work) ? timeline.work : null;
  const omittedRows = timeline && Number.isSafeInteger(timeline.omitted_rows) && timeline.omitted_rows > 0 ? timeline.omitted_rows : 0;
  const rawAll = isObj(board) && Array.isArray(board.work) ? board.work.filter(isObj) : [];
  const gapItems = rawAll.filter(r => typeof r.id === 'string' && /^page-gap:/.test(r.id.trim()))
    .map(r => (typeof r.item === 'string' ? r.item.trim() : ''));
  const rawRows = rawAll.filter(r => !/^(page-)?gap:/.test(typeof r.id === 'string' ? r.id.trim() : ''));
  const gapLines = [...(Array.isArray(build?.gaps) ? build.gaps.filter(g => typeof g === 'string') : []), ...gapItems];
  const rowsPartial = rawRows.length > MAX_ROWS || gapItems.some(t => !t || /\bwork\b/i.test(t))
    || gapLines.some(g => WORK_OMITTED_GAP_RE.test(g.trim()));
  const seen = new Map();
  for (const raw of rawRows.slice(0, MAX_ROWS)) {
    const id = typeof raw.id === 'string' ? raw.id : '';
    const m = ISSUE_ROW_ID_RE.exec(id);
    if (!m || raw.repo !== m[1] || raw.number !== Number(m[2])) continue;
    seen.set(id, seen.has(id) ? null : raw);
  }
  const rows = [...seen.values()].filter(Boolean);
  const byNumber = new Map();
  for (const row of rows) byNumber.set(row.number, (byNumber.get(row.number) || 0) + 1);
  const tasks = rows.map(row => {
    const entry = workTimeline && Object.hasOwn(workTimeline, row.id) ? workTimeline[row.id] : undefined;
    const time = workTimeline ? projectTaskSegments(entry, nowMs) : { status: 'unavailable', segs: [], other: [], beforeDay: false, sinceMs: NaN };
    const review = workTimeline ? projectTaskRounds(entry, nowMs) : { status: 'unavailable', rounds: [], partial: false };
    const limit = taskReviewLimit(entry, build, row.id, reviewCards);
    const state = taskRowState(row);
    const repoSlug = TASK_REPO_SLUG_RE.test(row.repo) ? `${row.repo}.${row.number}` : '';
    const slug = byNumber.get(row.number) === 1 ? String(row.number) : repoSlug;
    return {
      slug,
      rowId: row.id,
      repo: row.repo,
      number: row.number,
      lane: typeof row.lane === 'string' ? row.lane : '',
      id: taskLabel(row, row.number),
      tone: taskRowTone(state),
      word: taskRowWord(state),
      time,
      stageCoverage: entry?.task_stage_coverage,
      cost: build?.stale ? null : taskCost(build?.task_usage, row.id, entry?.task_worktree, nowMs)
        ?? taskCost(build?.usage, row.id, entry?.task_worktree, nowMs),
      limit,
      review,
      segs: time.segs,
      rounds: review.rounds,
      failed: limit?.failed ?? 0,
      ...summariseTaskSegs(time.segs),
    };
  });
  return { available: Boolean(workTimeline), omittedRows, rowsPartial, tasks };
}

// Exact identity: a bare number names a task only when one issue row carries it; "<repo>.<number>" names one row.
export function resolveTaskSlug(read, slug) {
  const m = typeof slug === 'string' ? TASK_SLUG_RE.exec(slug) : null;
  if (!m || !read) return null;
  const number = Number(m[2]);
  const hits = read.tasks.filter(t => t.number === number && (!m[1] || t.repo === m[1]));
  if (hits.length === 1) return { kind: 'task', task: hits[0] };
  if (hits.length > 1) return { kind: 'ambiguous', tasks: hits.filter(t => t.slug) };
  return { kind: 'missing', partial: read.rowsPartial, number, repo: m[1] || '' };
}

export function timelineStuckTasks(read) {
  if (!read || !read.available) return null;
  const rows = read.tasks.filter(t => t.slug && t.segs.length && t.total > 0)
    .sort((a, b) => b.total - a.total || a.rowId.localeCompare(b.rowId));
  return rows.length ? rows : null;
}

export function timelineStuckNote(read) {
  if (!read) return '';
  if (read.omittedRows > 0 || read.rowsPartial) return 'Partial read: some tasks were left out to fit the reply.';
  return '';
}

const ROUND_MARKS = {
  running: ['review', 'reviewing'], finished: ['neutral', 'finished'],
  pass: ['ok', 'PASS'], fail: ['danger', 'FAIL'],
};

function renderTaskRounds(task, { current }) {
  const C = ui();
  const { status, partial } = task.review;
  const { rounds } = task;
  const partialNote = partial ? `<p class="task-note" data-rounds-partial>Some earlier assignments are not in this read, so round numbers may start late.</p>` : '';
  if (status !== 'ok') {
    return `<div class="empty inline" data-rounds-unavailable><span class="eg">·</span><b>Review rounds unavailable</b><span>${C.esc(status === 'missing' ? 'This task has no Pod record in this read.' : 'The Pod record for this task could not be read.')}</span></div>`;
  }
  if (!rounds.length) {
    return current
      ? `<div class="empty inline"><span class="eg">·</span><b>No review yet</b><span>A review starts when the builder hands the work in.</span></div>${partialNote}`
      : `<div class="empty inline"><span class="eg">·</span><b>No finished review in the last read</b><span>A review that is running shows on the next fresh read.</span></div>${partialNote}`;
  }
  const list = rounds.map(r => {
    const [tone, word] = ROUND_MARKS[r.v];
    const mark = `<span class="st${r.v === 'running' ? ' p-review' : ''}">${C.sg(tone)}<span>${word}</span></span>`;
    const why = r.reason ? `<span class="task-round-reason">${C.esc(r.reason)}</span>` : '';
    const routeDetail = [r.route, r.routeReason].filter(Boolean).join('\n');
    const route = r.routeLabel ? `<span class="task-round-route" data-tip="${C.esc(routeDetail)}">${C.esc(r.routeLabel)}</span>` : '';
    return `<div class="data-row" data-round="${r.n}" data-round-state="${r.v}"><span class="task-round-result"><b class="t-h">Round ${r.n}</b>${mark}</span>${why}<span class="task-round-meta">${route}<span class="wt-when">${C.esc(chinaWhen(r.atMs, task.nowMs))}</span></span></div>`;
  }).join('');
  return `<div class="data-list sk-rounds">${list}</div>${partialNote}`;
}

function renderTaskTime(task) {
  const C = ui();
  const { status, segs, other, beforeDay } = task.time;
  if (!task.current || status !== 'ok' || !segs.length || !(task.total > 0)) {
    const why = status === 'unavailable' ? 'Stage times could not be read for this task.'
      : status === 'missing' ? 'This task has no timeline in this read.'
        : !task.current ? 'Stage times return on the next fresh read.'
          : task.stageCoverage ? 'No verified task intervals in this read.' : 'No working or review time is recorded for this task today.';
    return `<div class="task-col" data-task-time="${C.esc(status === 'ok' ? 'none' : status)}"><h3 class="sk-h">Time per stage</h3><div class="empty inline"><span class="eg">·</span><b>No stage times</b><span>${C.esc(why)}</span></div></div>`;
  }
  const u = task;
  const rows = STUCK_STAGES.filter(k => u.by[k] > 0 || task.stageCoverage).map(k => {
    if (!(u.by[k] > 0)) return `<tr><th scope="row">${C.esc(k)}</th><td class="num">Unknown</td><td></td><td></td></tr>`;
    const times = segs.filter(x => x[0] === k).length;
    const slow = k === u.slow;
    return `<tr${slow ? ' class="is-slow" data-slowest' : ''}><th scope="row"><span class="tl-key"><i class="tl-seg k-${C.esc(STUCK_STAGE_CLS[k])}"></i>${C.esc(k)}</span></th><td class="num hi">${C.esc(fmtMin(u.by[k]))}</td><td class="num">${Math.round((u.by[k] / u.total) * 100)}%</td><td>${slow ? '<b>slowest</b>' : ''}${times > 1 ? `${slow ? ' · ' : ''}${times} times` : ''}</td></tr>`;
  }).join('');
  const table = `<div class="tbl-wrap"><table class="tbl sk-tbl"><caption class="vh">${C.esc(`Time per stage for ${task.id}`)}</caption><thead><tr><th scope="col">Stage</th><th scope="col" class="num">Time</th><th scope="col" class="num">Share</th><th scope="col">Note</th></tr></thead><tbody>${rows}</tbody><tfoot><tr><th scope="row">Total</th><td class="num hi">${C.esc(fmtMin(u.total))}</td><td class="num">100%</td><td></td></tr></tfoot></table></div>`;
  const notes = [
    task.stageCoverage ? 'Total and shares cover verified intervals today. Earlier time and gaps are unknown.' : '',
    beforeDay ? 'Counted from 00:00 today.' : '',
    other.length ? `Not counted: ${other.map(([w, m]) => `${fmtMin(m)} ${w}`).join(', ')}.` : '',
  ].filter(Boolean);
  const noteHtml = notes.length ? `<p class="task-note" data-time-note>${C.esc(notes.join(' '))}</p>` : '';
  return `<div class="task-col" data-task-time="ok"><h3 class="sk-h">Time per stage <span class="hd-n">total ${C.esc(fmtMin(u.total))}</span></h3>${renderStuckBar(task)}${table}${noteHtml}</div>`;
}

const TASK_USD = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' });
const TASK_USD_WHOLE = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', maximumFractionDigits: 0 });

function renderTaskCost(task) {
  const C = ui();
  const cost = task.current && task.cost;
  if (!cost) {
    const why = task.stageCoverage ? 'No usage estimate is available for this task in this read.' : 'No per-task cost source yet.';
    return `<div class="task-col" data-task-cost="unavailable"><h3 class="sk-h">Cost so far <span class="hd-n">not available</span></h3><p class="task-note">${why}</p></div>`;
  }
  const amount = (value, total = false) => {
    if (!Number.isFinite(value) || value < 0) return 'Unknown';
    const formatter = total && Number.isInteger(value) ? TASK_USD_WHOLE : TASK_USD;
    return `<span role="img" aria-label="estimate at API list prices" data-tip="estimate at API list prices">≈</span> ${C.esc(formatter.format(value))}`;
  };
  const section = (heading, rows) => {
    const max = Math.max(0, ...rows.map(({ value }) => Number.isFinite(value.usd) ? value.usd : 0));
    const list = rows.map(({ label, value, provider }) => {
      const share = Number.isFinite(value.usd) && max > 0 ? 100 * (Math.max(value.usd, 0) / max) : 0;
      const partial = value.partial || value.priced === false || value.unpriced_tokens > 0;
      const identity = provider === 'agy' ? 'antigravity' : provider;
      const known = ['claude', 'codex', 'antigravity'].includes(identity);
      const icon = known ? `<span class="tc-provider">${C.provIc(identity)}<span class="vh">${C.esc(identity)} </span></span>` : '';
      return `<div class="tc-row"${known ? ` data-identity="${C.esc(identity)}"` : ''}><span class="tc-lbl">${icon}<span>${C.esc(label)}</span></span><span class="tc-bar" aria-hidden="true"><i style="width:${share}%"></i></span><span class="tc-usd">${amount(value.usd)}${partial ? ' · partial' : ''}</span></div>`;
    }).join('');
    return `<div class="tc-sec"><h4 class="sk-h">${heading}</h4>${list
      ? `<div class="tc-list">${list}</div>` : '<p class="task-note">Breakdown unavailable.</p>'}</div>`;
  };
  const models = Array.isArray(cost.models) ? cost.models.filter(isObj).map(value => ({
    label: cleanText(value.model, 100) || cleanText(value.provider, 100) || 'Unknown',
    provider: cleanText(value.provider, 100), value,
  })) : [];
  const rounds = Array.isArray(cost.rounds) ? cost.rounds.filter(isObj) : [];
  const byAssignment = new Map(task.rounds.map(r => [r.assignment, r]));
  const review = rounds.map(r => {
    const observed = Array.isArray(r.assignments) ? r.assignments.map(a => byAssignment.get(a)) : [];
    const label = observed.length && observed.every(Boolean)
      ? observed.map(round => `Round ${round.n} · ${ROUND_MARKS[round.v][1]}`).join(' + ')
      : 'Review interval';
    return { label, value: { ...r, partial: r.partial || Array.isArray(r.models) && r.models.some(m => m?.priced === false) } };
  });
  const buckets = cost.attribution;
  const bucketRows = entries => entries.filter(([key]) => buckets?.[key]?.tokens > 0)
    .map(([key, label]) => ({ label, value: buckets[key] }));
  const attribution = [
    ...bucketRows([['build', 'Build']]),
    ...(review.length ? review : bucketRows([['review', 'Reviews combined']])),
    ...bucketRows([['unmatched', 'Unmatched'], ['ambiguous', 'Ambiguous']]),
  ];
  return `<div class="task-col" data-task-cost="ok"><h3 class="sk-h tc-head"><span>Cost so far <span class="hd-n">${amount(cost.usd, true)}</span></span><span class="hd-n">≈ estimates at API list prices</span></h3>
    <p class="task-note">Usage for this worktree from ${C.esc(chinaWhen(parseMs(cost.window_start), task.nowMs))} through ${C.esc(chinaWhen(parseMs(cost.window_end), task.nowMs))}, within the rolling 7-day ${C.esc(zoneLabel)} window.${cost.partial || cost.unpriced_tokens > 0 ? ' Coverage, pricing or breakdown is partial.' : ''}</p>
    ${section('By model', models)}
    ${section('By review round', attribution)}</div>`;
}

export function renderTaskBody(task, { current = true, nowMs = Date.now() } = {}) {
  const C = ui();
  const t = { ...task, current, nowMs, rounds: current ? task.rounds : task.rounds.filter(r => r.v !== 'running') };
  const since = current && Number.isFinite(task.time.sinceMs)
    ? `<span class="wt-when">since ${C.esc(chinaClock(task.time.sinceMs))}</span>` : '';
  const limit = current && task.limit
    ? `<p class="alert warn" data-two-fail>${C.sg('warn')} <b>${task.limit.failed} reviews failed.</b> The limit was reached. ${C.esc(task.limit.next)}</p>` : '';
  return `<section class="panel" data-task="${C.esc(task.slug)}" data-task-row="${C.esc(task.rowId)}">
    <div class="panel-hd"><span class="hd-l"><span>This task so far</span></span><span class="hd-r">${C.repo(task.repo)}${C.st(task.tone, task.word)}${since}</span></div>
    <div class="panel-body"><h2 class="step-title">${C.iss(task.id)}: time and cost</h2>
      <h3 class="sk-h">Review rounds <span class="hd-n">${t.review.status === 'ok' ? `${t.rounds.length}${t.review.partial ? '+' : ''}` : '—'}</span></h3>${renderTaskRounds(t, { current })}${limit}<div class="task-split">${renderTaskTime(t)}${renderTaskCost(t)}</div>
      <a href="${C.url('/agents')}" class="btn" style="align-self:flex-start">${C.ic('map', 'ic-sm')}<span>Show its agents on the map</span></a>
    </div>
  </section>`;
}

// ---- Work tab strip & Top-bar / Needs you inbox sync ----

function closePlaceMenu(page, { restoreFocus = false } = {}) {
  const bar = page?.querySelector(':scope > .utb');
  const menu = bar?.querySelector('[data-place-menu]');
  const btn = bar?.querySelector('.utb-place');
  if (!menu || menu.hidden) return false;
  menu.hidden = true;
  if (btn) {
    btn.setAttribute('aria-expanded', 'false');
    if (restoreFocus) btn.focus({ preventScroll: true });
  }
  return true;
}

export function closeWorkInbox(page, { restoreFocus = false } = {}) {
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

function buildWorkInboxElement(inbox, id, mode) {
  const C = ui();
  const safeCards = Array.isArray(inbox?.cards) ? inbox.cards : [];
  const safePosts = Array.isArray(inbox?.posts) ? inbox.posts : [];
  const coverage = inbox?.coverage || 'complete';
  const notice = cleanText(inbox?.notice, MAX_TEXT);
  const total = safeCards.length + safePosts.length;
  let markup = '';
  if (mode === 'ready' && !(coverage === 'unavailable' && total === 0)) {
    markup = C.rmR(C.raw(C.inboxList({ cards: safeCards, posts: safePosts }, id)));
  } else {
    const isUnavailCoverage = mode === 'ready' && coverage === 'unavailable';
    const title = mode === 'loading' ? 'Loading Needs you…'
      : mode === 'denied' ? 'Session authorization required'
        : 'Needs you unavailable';
    const detail = mode === 'loading' ? 'Waiting for the initial Workboard read.'
      : mode === 'denied' ? 'Sign in again to view open owner items.'
        : isUnavailCoverage && notice ? notice
          : 'Open items will appear once the Workboard read succeeds.';
    const tone = mode === 'denied' ? 'danger' : 'neutral';
    const covAttr = isUnavailCoverage ? ' data-inbox-coverage="unavailable"' : '';
    markup = `<div class="inbox" id="${C.esc(id)}" role="dialog" aria-label="Needs you" data-inbox tabindex="-1"${covAttr}>
      <div class="inbox-hd"><h3>Needs you <span class="hd-n">—</span></h3><button type="button" class="btn ghost ibtn sm" data-inbox-toggle aria-label="Close the list">${C.ic('close', 'ic-xs')}</button></div>
      <div class="inbox-body t-scroll" tabindex="0" role="region" aria-label="Needs you"><div class="empty inline"><span class="eg t-${tone}">${C.sg(tone)}</span><b>${C.esc(title)}</b><span>${C.esc(detail)}</span></div></div>
    </div>`;
  }
  const fragment = window.CESite.nodes(markup);
  const el = fragment.firstElementChild;
  if (!el) return null;
  const entries = [...safeCards, ...safePosts];
  const links = [...el.querySelectorAll('a.lrow[href]')];
  links.forEach((link, idx) => {
    const rawHref = link.getAttribute('href') || '';
    const safe = safeLocalHref(rawHref.startsWith('#/') ? rawHref.slice(1) : rawHref);
    link.setAttribute('href', safe || '/steps');
    const key = entries[idx]?.key;
    if (key) link.setAttribute('data-inbox-key', key);
    else if (safe && safe !== '/steps') {
      link.setAttribute('data-inbox-key', `${link.getAttribute('data-inbox-row') || 'row'}:${safe}:${idx}`);
    }
  });
  if (mode === 'ready' && (coverage === 'partial' || coverage === 'unavailable')) {
    el.setAttribute('data-inbox-coverage', coverage);
    const hdCount = el.querySelector('.inbox-hd .hd-n');
    if (hdCount) hdCount.textContent = total > 0 ? `${total}+` : (coverage === 'partial' ? '0+' : '—');
    const body = el.querySelector('.inbox-body');
    if (body) {
      body.setAttribute('aria-label', total > 0 ? `Needs you: at least ${total} ${total === 1 ? 'item' : 'items'}` : 'Needs you');
      const msg = notice || (coverage === 'unavailable'
        ? 'Current owner cards are unavailable.'
        : 'Some owner cards could not be verified.');
      if (total === 0) {
        const emptyHtml = `<div class="empty inline" data-inbox-coverage-notice="${C.esc(coverage)}"><span class="eg t-neutral">${C.sg('neutral')}</span><b>No open item shown</b><span>${C.esc(msg)}</span></div>`;
        body.replaceChildren(window.CESite.nodes(emptyHtml));
      } else {
        const bannerHtml = `<p class="inbox-notice" role="status" data-inbox-coverage-notice="${C.esc(coverage)}">${C.esc(msg)}</p>`;
        body.prepend(window.CESite.nodes(bannerHtml));
      }
    }
  }
  return el;
}

function captureInboxFocus(existing) {
  if (!existing) return null;
  const active = document.activeElement;
  if (!active || !existing.contains(active)) return null;
  if (active.matches('[data-inbox-toggle]')) return { kind: 'close' };
  const row = active.closest('a.lrow[href]');
  if (row && existing.contains(row)) {
    const rows = [...existing.querySelectorAll('a.lrow[href]')];
    return {
      kind: 'row',
      key: row.getAttribute('data-inbox-key') || '',
      href: row.getAttribute('href') || '',
      index: rows.indexOf(row),
    };
  }
  if (active.matches('.inbox-body')) return { kind: 'body' };
  return { kind: 'dialog' };
}

function restoreInboxFocus(nextEl, saved) {
  if (!nextEl || !saved) return;
  let target = null;
  if (saved.kind === 'close') {
    target = nextEl.querySelector('[data-inbox-toggle]');
  } else if (saved.kind === 'row') {
    const rows = [...nextEl.querySelectorAll('a.lrow[href]')];
    target = (saved.key ? rows.find(r => r.getAttribute('data-inbox-key') === saved.key) : null)
      || (saved.href ? rows.find(r => r.getAttribute('href') === saved.href) : null)
      || (rows.length ? rows[Math.min(Math.max(0, saved.index), rows.length - 1)] : null)
      || nextEl.querySelector('.inbox-body')
      || nextEl.querySelector('[data-inbox-toggle]');
  } else if (saved.kind === 'body') {
    target = nextEl.querySelector('.inbox-body');
  } else {
    target = nextEl;
  }
  if (target && typeof target.focus === 'function') target.focus({ preventScroll: true });
}

export function openWorkInbox(page, inbox, { focus = true, mode = 'ready' } = {}) {
  const bar = page?.querySelector(':scope > .utb');
  const btn = bar?.querySelector('.utb-inbox[data-inbox-toggle]');
  if (!bar || !btn || typeof window.CESite?.nodes !== 'function') return;
  closePlaceMenu(page);
  window.CESite?.closeMoreMenu?.(page);
  const id = btn.getAttribute('aria-controls') || 'inbox-work';
  const nextEl = buildWorkInboxElement(inbox, id, mode);
  if (!nextEl) return;
  const allExisting = [...bar.querySelectorAll('[data-inbox]')];
  const existing = allExisting[0] || null;
  for (const extra of allExisting.slice(1)) extra.remove();

  btn.setAttribute('aria-expanded', 'true');
  if (existing && existing.isEqualNode(nextEl)) {
    if (focus) existing.querySelector('[data-inbox-toggle]')?.focus({ preventScroll: true });
    return;
  }
  const savedFocus = captureInboxFocus(existing);
  const prevBody = existing?.querySelector('.inbox-body');
  const savedScrollTop = prevBody ? prevBody.scrollTop : null;
  if (existing) existing.replaceWith(nextEl);
  else bar.append(nextEl);
  if (savedScrollTop !== null) {
    const nextBody = nextEl.querySelector('.inbox-body');
    if (nextBody) nextBody.scrollTop = savedScrollTop;
  }
  if (savedFocus) restoreInboxFocus(nextEl, savedFocus);
  else if (focus) nextEl.querySelector('[data-inbox-toggle]')?.focus({ preventScroll: true });
}

export function bindWorkTopBar(page, { getState, isConnected, onInboxLink }) {
  if (!page || page.dataset.workTopBarWired === '1') return;
  page.dataset.workTopBarWired = '1';

  const togglePlace = () => {
    const bar = page.querySelector(':scope > .utb');
    const btn = bar?.querySelector('.utb-place');
    if (!bar || !btn || typeof window.CESite?.nodes !== 'function') return;
    let menu = bar.querySelector('[data-place-menu]');
    if (!menu) {
      const C = ui();
      const markup = `<div class="menu utb-place-menu" id="work-place-menu" data-place-menu role="menu" aria-label="Switch page" hidden>${PLACE_LINKS.map(([key, label, icon, href]) =>
        `<a class="menu-item" role="menuitem" href="${C.url(href)}"${key === 'work' ? ' aria-current="page"' : ''}>${C.ic(icon, 'ic-sm')}<span>${C.esc(label)}</span></a>`
      ).join('')}</div>`;
      bar.append(window.CESite.nodes(markup));
      menu = bar.querySelector('[data-place-menu]');
      btn.setAttribute('aria-controls', 'work-place-menu');
    }
    const open = menu.hidden;
    if (open) {
      closeWorkInbox(page);
      window.CESite?.closeMoreMenu?.(page);
    }
    menu.hidden = !open;
    btn.setAttribute('aria-expanded', String(open));
    if (open) menu.querySelector('a.menu-item')?.focus({ preventScroll: true });
  };

  page.addEventListener('click', e => {
    if (!isConnected()) return;
    const target = e.target.closest ? e.target : e.target.parentElement;
    if (!target) return;
    const placeBtn = target.closest('.utb .utb-place');
    if (placeBtn && placeBtn.closest('.page') === page) {
      togglePlace();
      return;
    }
    const inboxToggle = target.closest('.utb [data-inbox-toggle]');
    if (inboxToggle && inboxToggle.closest('.page') === page) {
      if (!closeWorkInbox(page, { restoreFocus: true })) {
        const st = getState();
        const mode = !st ? 'loading' : st.authDenied ? 'denied' : st.unavailable ? 'unavailable' : 'ready';
        openWorkInbox(page, mode === 'ready' ? st.inbox : { cards: [], posts: [] }, { mode });
      }
      return;
    }
    const inboxLink = target.closest('.utb [data-inbox] a.lrow[href]');
    if (inboxLink && inboxLink.closest('.page') === page && onInboxLink) {
      if (onInboxLink(inboxLink.getAttribute('href') || '', e) === true) {
        closeWorkInbox(page);
        return;
      }
    }
    if (!target.closest('.utb')) {
      closeWorkInbox(page);
      closePlaceMenu(page);
    } else if (!target.closest('.utb-place') && !target.closest('[data-place-menu]')) {
      closePlaceMenu(page);
    }
  });

  page.addEventListener('keydown', e => {
    if (!isConnected() || e.key !== 'Escape') return;
    const target = e.target.closest ? e.target : e.target.parentElement;
    if ((target?.closest('[data-place-menu]') || target?.closest('.utb-place')) && closePlaceMenu(page, { restoreFocus: true })) {
      e.stopPropagation();
      return;
    }
    if (target?.closest('.utb') && closeWorkInbox(page, { restoreFocus: true })) {
      e.stopPropagation();
    }
  });
}

export function syncWorkTopBar(element, { subject, status, tone = 'ok', working, inbox, atMs, authDenied = false,
  unavailable = false, readerState }) {
  const page = element?.closest('.page');
  const site = typeof window !== 'undefined' ? window.CESite : null;
  if (!page || !site) return;
  const wasOpen = Boolean(page.querySelector(':scope > .utb [data-inbox]'));
  const refreshing = readerState && !authDenied && (readerState.boardInFlight || readerState.answersInFlight);
  site.setStatus(element, refreshing
    ? { subject, status: readerState.readFailed ? 'Reconnecting…' : 'Updating…', live: 'busy' }
    : { subject, status, tone, live: readerState?.readFailed ? 'stale' : undefined });
  const safeInbox = authDenied || unavailable ? { cards: [], posts: [] } : (inbox || { cards: [], posts: [] });
  site.drawBar(page, {
    working: !authDenied && !unavailable && Number.isSafeInteger(working) ? working : null,
    at: new Date(Number.isFinite(atMs) ? atMs : Date.now()),
    inbox: safeInbox,
  });
  if (wasOpen) {
    const mode = authDenied ? 'denied' : unavailable ? 'unavailable' : 'ready';
    openWorkInbox(page, safeInbox, { focus: false, mode });
  }
}

export function focusKeyAttr(prefix, raw) {
  return stableFocusKey(prefix, raw);
}
