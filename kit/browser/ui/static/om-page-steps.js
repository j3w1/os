// Steps list (/steps) and Step detail (/steps/<id>) page adapter on the carried v3.2.4 template (#790 R2, R3, R6).
// Reads only /api/om?view=board and /api/om?view=answers through om-work-read.js.
// Zero banned HTML sinks; all HTML reaches the page only through CESite.nodes().

import {
  CARD_SLUG_RE,
  RECENT_ANSWERS_LIMIT,
  REFRESH_MS,
  STEP_ID_RE,
  chinaClock,
  chinaWhen,
  cleanText,
  createWorkReader,
  isObj,
  plural,
  replaceWithCssom,
  selectTextNode,
  showCopyFeedback,
  stableFocusKey,
} from './om-work-read.js';

import {
  bindWorkTopBar,
  closeWorkInbox,
  extractBoardWorkState,
  formatAskedBy,
  partCounts,
  readTimelineTasks,
  renderStepParts,
  renderStuckPanel,
  renderTaskBody,
  renderTaskBrief,
  resolveTaskSlug,
  syncWorkTopBar,
  timelineStuckNote,
  timelineStuckTasks,
  validateStuckTasks,
} from './om-work-pages.js';

const STEP_DETAIL_PATH_RE = /^\/steps\/([a-z0-9][a-z0-9._-]{0,63})$/;
const STEP_CARD_PATH_RE = /^\/steps\/(card-[a-f0-9]{64})$/;
const ARRIVAL_PULSE_MS = 2000;
const ui = () => globalThis.CEUI;

function routeKeyFromLocation(loc = window.location) {
  const path = typeof loc?.pathname === 'string' ? loc.pathname : '';
  const search = typeof loc?.search === 'string' ? loc.search : '';
  const hash = typeof loc?.hash === 'string' ? loc.hash : '';
  return `${path}${search}${hash}`;
}

export function stepIdFromLocation(loc = window.location) {
  const path = typeof loc?.pathname === 'string' ? loc.pathname : '';
  if (STEP_CARD_PATH_RE.test(path)) return '';
  const match = STEP_DETAIL_PATH_RE.exec(path);
  return match ? match[1] : '';
}

export function landedSlugFromLocation(loc = window.location) {
  const path = typeof loc?.pathname === 'string' ? loc.pathname : '';
  const cardMatch = STEP_CARD_PATH_RE.exec(path);
  if (cardMatch) return cardMatch[1];
  const hash = typeof loc?.hash === 'string' ? loc.hash : '';
  if (hash.startsWith('#step-')) {
    try {
      const slug = decodeURIComponent(hash.slice(6));
      return STEP_ID_RE.test(slug) || CARD_SLUG_RE.test(slug) ? slug : '';
    } catch {
      return '';
    }
  }
  if (hash.startsWith('#row=')) {
    try {
      const decoded = decodeURIComponent(hash.slice('#row='.length));
      if (!decoded.startsWith('owner:')) return '';
      const slug = decoded.slice('owner:'.length);
      return STEP_ID_RE.test(slug) ? slug : '';
    } catch {
      return '';
    }
  }
  return '';
}

function breadcrumbLabelForStep(step) {
  if (!step) return 'Step';
  const explicit = cleanText(step.shortTitle, 64);
  if (explicit) return explicit;
  const issueMatch = /^(#\d+)\s*(?:\([^)]*\))?:?\s*(.*)$/.exec(step.title);
  if (issueMatch) {
    const rest = issueMatch[2].trim();
    return rest ? `${issueMatch[1]} ${rest.slice(0, 40)}` : issueMatch[1];
  }
  return step.title.length > 48 ? step.title.slice(0, 47) + '…' : step.title;
}

// ---- Steps & Step detail Model Builder (pure, exported for unit tests) ----

export function buildStepsModel(boardPayload, answersPayload = null, nowMs = Date.now(), options = {}) {
  const { authDenied = false, readFailed = false, answersFailed = false, answersPending = false, lastGoodClock = '' } = options;
  const base = extractBoardWorkState(boardPayload, answersPayload, nowMs, {
    authDenied, readFailed, answersFailed, answersPending,
  });

  if (base.unavailable) {
    const notice = authDenied
      ? 'Session authorization is required. Sign in again to read Steps.'
      : 'Steps data is unavailable. Waiting for the next read.';
    return {
      ...base,
      nowMs,
      nowClock: chinaClock(nowMs),
      lastGoodClock,
      staleNotice: notice,
      waitingItems: [],
      cachedOpenSteps: [],
      oldestWaitingMs: NaN,
      historyRows: [],
      historyTotal: 0,
      stuck: null,
      stuckNote: '',
      taskRead: null,
    };
  }

  const { cards, openSteps, cachedOpenSteps = [], waitingSteps, settledSteps, recentAnswers, build } = base;

  // Combined open items (oldest first), derived strictly from a current observation.
  const waitingItems = base.current
    ? [
      ...cards.cards.map(c => ({ kind: 'card', sortMs: c.openedAtMs, slug: c.slug, data: c })),
      ...openSteps.map(s => ({ kind: 'step', sortMs: Number.isFinite(s.createdMs) ? s.createdMs : Infinity, slug: s.id, data: s })),
    ].sort((a, b) => a.sortMs - b.sortMs)
    : [];

  const oldestWaitingMs = waitingItems.find(x => Number.isFinite(x.sortMs))?.sortMs ?? NaN;

  // Recent answers + settled steps combined, newest first.
  const settledHistory = settledSteps.map(s => ({
    kind: 'settled',
    id: s.id,
    time: Number.isFinite(s.updatedMs) ? chinaWhen(s.updatedMs, nowMs) : '',
    title: s.title,
    answer: s.status === 'done' ? 'Done' : 'Dropped',
    sortMs: Number.isFinite(s.updatedMs) ? s.updatedMs : 0,
    href: `/steps/${encodeURIComponent(s.id)}`,
  }));
  const answerHistory = recentAnswers.rows.map(r => ({
    kind: 'answer',
    time: r.time,
    title: r.title,
    answer: r.answer,
    sortMs: r.sortMs,
    href: '',
  }));
  const historyRows = [...answerHistory, ...settledHistory]
    .sort((a, b) => b.sortMs - a.sortMs)
    .slice(0, RECENT_ANSWERS_LIMIT);
  const historyTotal = recentAnswers.total + settledSteps.length;

  // Where work gets stuck: the X4 build.stuck contract when a producer sends it, else the validated Workboard timeline.
  const taskRead = readTimelineTasks(base.board, build, nowMs, {
    ownerCards: base.cards.cards,
    answerProofs: base.recentAnswers.proofs,
  });
  const fixedStuck = validateStuckTasks(build.stuck);
  const stuck = fixedStuck || (base.current ? timelineStuckTasks(taskRead) : null);
  const stuckNote = fixedStuck ? '' : timelineStuckNote(taskRead);

  // Preserve optional step short_title if a fixture/producer carries it.
  const rawSteps = Array.isArray(base.board?.steps) ? base.board.steps : [];
  for (const raw of rawSteps) {
    if (!isObj(raw) || typeof raw.id !== 'string') continue;
    const entry = base.allStepsById.get(raw.id);
    if (entry && typeof raw.short_title === 'string') {
      entry.shortTitle = cleanText(raw.short_title, 64);
    }
  }

  let staleNotice = '';
  if (readFailed) {
    staleNotice = `Refresh failed. Showing last read${lastGoodClock ? ` ${lastGoodClock}` : ''}; live actions are paused until a fresh read succeeds.`;
  } else if (!base.snapshotFresh) {
    staleNotice = `Showing a stale Workboard snapshot${lastGoodClock ? ` (last read ${lastGoodClock})` : ''}; live actions are paused until a fresh read arrives.`;
  }

  return {
    ...base,
    nowMs,
    nowClock: chinaClock(nowMs),
    lastGoodClock,
    staleNotice,
    waitingItems,
    cachedOpenSteps,
    oldestWaitingMs,
    historyRows,
    historyTotal,
    stuck,
    stuckNote,
    taskRead,
  };
}

// ---- Renderers (pure markup builders using CEUI) ----

function renderHistoryDisclosure(model, { open = false } = {}) {
  const C = ui();
  const shown = model.historyRows.length;
  const total = model.historyTotal;
  const sum = `Recent answers and settled steps · ${shown} of ${total}`;
  const ans = model.recentAnswers;
  const body = shown
    ? `<div class="ans-list">${model.historyRows.map(r => {
      const label = r.href
        ? `<a href="${C.url(r.href)}" data-step-nav="${C.esc(r.id)}">${C.iss(r.title)}</a>`
        : C.iss(r.title);
      return `<div class="ans-row"><span class="at">${C.esc(r.time)}</span><span>${label}</span><span class="ans-a">${C.sg('ok')} ${C.esc(r.answer)}</span></div>`;
    }).join('')}</div>`
    : `<div class="ans-list"><div class="ans-row"><span class="at">—</span><span>${C.esc(ans.notice || 'No recent answers or settled steps in this read.')}</span><span class="ans-a"></span></div></div>`;
  return `<details class="disc recent-ans" data-recent-answers${open ? ' open' : ''}><summary data-focus-id="recent-answers-summary"><span>${C.esc(sum)}</span><span class="sum-r">newest first</span></summary>${body}</details>`;
}

function renderWaitCard(entry, index, model, landedSlug, arrivedPulse = true) {
  const C = ui();
  const isOldest = index === 0 && model.waitingItems.length > 1;
  const arrivedAttr = landedSlug && landedSlug === entry.slug
    ? (arrivedPulse ? ' data-arrived' : ' data-arrived="settled"')
    : '';
  if (entry.kind === 'card') {
    const c = entry.data;
    const idAttr = c.slug ? ` id="step-${C.esc(c.slug)}"` : '';
    const actionFocus = c.slug ? ` data-focus-id="${C.esc(stableFocusKey('card', c.slug))}:${c.isSignin ? 'github' : 'telegram'}"` : '';
    const expiresAttr = c.expiresAtMs ? ` data-card-expires="${c.expiresAtMs}"` : '';
    const time = chinaWhen(c.openedAtMs, model.nowMs);
    if (c.isSignin) {
      const meta = c.meta || 'Passwords';
      const canAct = !model.actionsDisarmed && Boolean(c.href);
      const action = canAct
        ? `<a class="brand-btn" data-identity="github"${actionFocus} href="${C.url(c.href)}">${C.ic('github', 'ic-sm')}<span>Open GitHub sign-in</span></a>`
        : `<button type="button" class="brand-btn" data-identity="github"${actionFocus} disabled aria-disabled="true">${C.ic('github', 'ic-sm')}<span>Open GitHub sign-in</span></button>`;
      return `<article class="wait-card"${idAttr} data-wait-kind="signin"${expiresAttr}${arrivedAttr}><div class="wait-card-top">${C.kindInline('github', 'GitHub sign-in', 'github')}<span class="wt-when">${C.esc(time)}${isOldest ? ' · oldest' : ''}</span></div>
        <div class="wait-card-title">${C.iss(c.title)}</div><div class="wait-card-meta">${C.esc(meta)}</div>${action}</article>`;
    }
    const metaBits = [
      c.from && formatAskedBy(c.from),
      c.expiresAtMs && `expires ${chinaWhen(c.expiresAtMs, model.nowMs)}`,
    ].filter(Boolean).join(' · ');
    const optsHtml = c.options.length
      ? `<div class="wait-card-opts"><span>Options:</span>${c.options.map(o => `<span class="wait-card-opt">${C.esc(o)}</span>`).join('')}</div>`
      : '';
    const canAct = !model.actionsDisarmed && Boolean(model.cards.telegram);
    const action = canAct
      ? `<a class="brand-btn" data-identity="telegram"${actionFocus}${expiresAttr} href="${C.url(model.cards.telegram)}" target="_blank" rel="noopener noreferrer">${C.ic('send', 'ic-sm')}<span>Answer in Telegram</span></a>`
      : `<button type="button" class="brand-btn" data-identity="telegram"${actionFocus} disabled aria-disabled="true">${C.ic('send', 'ic-sm')}<span>Answer in Telegram</span></button>`;
    return `<article class="wait-card"${idAttr} data-wait-kind="card"${expiresAttr}${arrivedAttr}><div class="wait-card-top">${C.kindInline('send', 'Telegram card', 'telegram')}<span class="wt-when">${C.esc(time)}${isOldest ? ' · oldest' : ''}</span></div>
      <div class="wait-card-title">${C.iss(c.title)}</div><div class="wait-card-meta">${C.rmR(C.raw(C.esc(metaBits)))}</div>${optsHtml}${action}</article>`;
  }
  const s = entry.data;
  const cached = entry.kind === 'cached-step';
  const focusId = stableFocusKey('step', s.id);
  const time = Number.isFinite(s.createdMs) ? chinaWhen(s.createdMs, model.nowMs) : '';
  const counts = partCounts(s.parts);
  const metaBits = [
    s.from && formatAskedBy(s.from),
    counts,
  ].filter(Boolean).join(' · ');
  return `<article class="wait-card" id="step-${C.esc(s.id)}" data-wait-kind="${cached ? 'cached-step' : 'step'}"${arrivedAttr}><div class="wait-card-top">${C.kindInline('steps', cached ? 'Last read step' : 'Owner step')}<span class="wt-when">${C.esc(time)}${!cached && isOldest ? ' · oldest' : ''}</span></div>
    <div class="wait-card-title">${C.iss(s.title)}</div><div class="wait-card-meta">${C.rmR(C.raw(C.esc(metaBits)))}</div>
    <a class="wait-act" data-step-nav="${C.esc(s.id)}" data-focus-id="${C.esc(focusId)}:open" href="${C.url('/steps/' + encodeURIComponent(s.id))}">${C.ic('steps', 'ic-sm')}<span>Open step</span></a></article>`;
}

function renderUndeliveredCards(failed) {
  if (!Array.isArray(failed) || !failed.length) return '';
  const C = ui();
  return `<section class="wait-undelivered" aria-label="Telegram cards not delivered" data-undelivered-cards>
    <div class="wait-undelivered-hd">${C.sg('warn')}<span>Telegram cards not delivered</span><span class="hd-n">${failed.length}</span></div>
    <ul class="wait-undelivered-list">${failed.map(item => `<li>${C.iss(item.title)}</li>`).join('')}</ul>
  </section>`;
}

function renderWaitingStepsSection(model) {
  if (!model.waitingSteps.length) return '';
  const C = ui();
  const rows = model.waitingSteps.map(s => {
    const focusId = stableFocusKey('waiting-step', s.id);
    const when = Number.isFinite(s.createdMs) ? chinaWhen(s.createdMs, model.nowMs) : '';
    return `<div class="data-row" data-waiting-step="${C.esc(s.id)}"><span class="wt-left">${C.st('queued', 'waiting')}<a href="${C.url('/steps/' + encodeURIComponent(s.id))}" data-step-nav="${C.esc(s.id)}" data-focus-id="${C.esc(focusId)}">${C.iss(s.title)}</a><span class="t-m">${C.esc(`waits on: ${s.blocker}`)}</span></span><span class="wt-left">${when ? `<span class="wt-when">${C.esc(when)}</span>` : ''}<a class="btn sm" href="${C.url('/steps/' + encodeURIComponent(s.id))}" data-step-nav="${C.esc(s.id)}" data-focus-id="${C.esc(focusId)}:btn">Open step</a></span></div>`;
  }).join('');
  const waitHd = model.current
    ? `<span class="hd-l">Waiting steps <span class="hd-n">${model.waitingSteps.length}</span></span><span class="hd-r">blocked until prerequisite finishes</span>`
    : `<span class="hd-l">Last read waiting steps <span class="hd-n">${C.esc(model.lastGoodClock ? `last read ${model.lastGoodClock}` : 'stale')}</span></span><span class="hd-r">current readiness unavailable</span>`;
  return `<section class="panel" data-waiting-steps aria-label="Waiting steps">
    <div class="panel-hd">${waitHd}</div>
    <div class="data-list">${rows}</div>
  </section>`;
}

export function renderStepsListMarkup(model, uiState = {}) {
  const C = ui();
  const staleHtml = model.staleNotice
    ? `<p class="steps-notice${model.authDenied ? ' is-danger' : ''}" role="status" data-steps-stale>${C.esc(model.staleNotice)}</p>`
    : '';

  if (model.unavailable) {
    const tone = model.authDenied ? 'danger' : 'warn';
    const heading = model.authDenied ? 'Session authorization required' : 'Steps unavailable';
    return `
    <main class="dash" data-steps-view aria-label="Steps">
      ${staleHtml}
      <section class="panel" data-steps-unavailable="1">
        <div class="empty"><span class="eg t-${tone}">${C.sg(tone)}</span><b>${C.esc(heading)}</b><span>${C.esc(model.staleNotice)}</span><button type="button" class="btn sm" data-work-refresh>Refresh</button></div>
      </section>
    </main>`;
  }

  const count = model.waitingItems.length;
  const noticeHtml = model.cards.notice
    ? `<p class="wait-panel-notice" role="status" data-cards-notice>${C.esc(model.cards.notice)}</p>`
    : '';
  const undeliveredHtml = renderUndeliveredCards(model.cards.failed);
  const historyHtml = renderHistoryDisclosure(model, { open: Boolean(uiState.recentAnswersOpen) });

  let mainPanel = '';
  if (!model.current) {
    const cachedEntries = (model.cachedOpenSteps || []).map(s => ({ kind: 'cached-step', slug: s.id, data: s }));
    const whenTag = model.lastGoodClock ? `last read ${model.lastGoodClock}` : 'stale read';
    if (cachedEntries.length > 0) {
      const cardsMarkup = cachedEntries.map((entry, idx) => renderWaitCard(entry, idx, model, uiState.landedSlug || '', uiState.arrivedPulse !== false)).join('');
      const listWrap = cachedEntries.length <= 3
        ? `<div class="wait-band-h">${cardsMarkup}</div>`
        : `<div class="wait-scroll t-scroll" tabindex="0" role="region" aria-label="Last read steps" data-land-scroll>${cardsMarkup}</div>`;
      mainPanel = `<section class="panel" data-steps-cached="1" aria-label="Last read steps">
        <div class="panel-hd"><span class="hd-l"><span>${C.sg('neutral')} Last read steps</span><span class="hd-n">${C.esc(whenTag)}</span></span><span class="hd-r">current readiness unavailable</span></div>
        ${noticeHtml}${listWrap}${historyHtml}
      </section>`;
    } else {
      mainPanel = `<section class="panel" data-steps-empty data-steps-cached="1">
        ${noticeHtml}
        <div class="empty"><span class="eg t-neutral">${C.sg('neutral')}</span><b>Current steps unavailable</b><span>${C.esc(`Showing ${whenTag}. Readiness and live counts will return on the next fresh read.`)}</span></div>
        ${historyHtml}
      </section>`;
    }
  } else if (count === 0) {
    const emptyTone = model.cards.complete ? 'ok' : 'neutral';
    const emptyTitle = model.cards.complete ? 'No open steps' : 'No open steps shown';
    const owner = C.deployment?.owner || 'owner';
    const emptySub = model.cards.complete ? `Nothing waits on ${owner}.` : 'Current owner cards could not be fully verified in this read.';
    mainPanel = `<section class="panel" data-steps-empty>
      ${noticeHtml}${undeliveredHtml}
      <div class="empty"><span class="eg t-${emptyTone}">${C.sg(emptyTone)}</span><b>${C.esc(emptyTitle)}</b><span>${C.esc(emptySub)}</span></div>
      ${historyHtml}
    </section>`;
  } else {
    const cardsMarkup = model.waitingItems.map((entry, idx) => renderWaitCard(entry, idx, model, uiState.landedSlug || '', uiState.arrivedPulse !== false)).join('');
    const owner = C.deployment?.owner || 'owner';
    const listWrap = count <= 3
      ? `<div class="wait-band-h">${cardsMarkup}</div>`
      : `<div class="wait-scroll t-scroll" tabindex="0" role="region" aria-label="${C.esc(`${count} items waiting on ${owner}`)}" data-land-scroll>${cardsMarkup}</div>`;
    mainPanel = `<section class="wait-panel" data-d32-group="steps" aria-label="Open steps">
      <div class="panel-hd"><span class="hd-l"><span><i class="sg t-warn g-warn" aria-hidden="true"></i> ${count} waiting on ${C.esc(owner)}</span></span><span class="hd-r">oldest first</span></div>
      ${noticeHtml}${undeliveredHtml}${listWrap}${historyHtml}
    </section>`;
  }

  const waitingStepsHtml = renderWaitingStepsSection(model);
  const stuckHtml = model.stuck ? renderStuckPanel(model.stuck, { note: model.stuckNote }) : '';

  return `
  <main class="dash" data-steps-view aria-label="Steps">
    ${staleHtml}${mainPanel}${waitingStepsHtml}${stuckHtml}
  </main>
  <span class="vh" role="status" aria-live="polite" aria-atomic="true" data-copy-status></span>`;
}

export function renderStepDetailMarkup(model, stepId, { copyDisarmed = false } = {}) {
  const C = ui();
  const staleHtml = model.staleNotice
    ? `<p class="steps-notice${model.authDenied ? ' is-danger' : ''}" role="status" data-steps-stale>${C.esc(model.staleNotice)}</p>`
    : '';

  if (model.unavailable) {
    const tone = model.authDenied ? 'danger' : 'warn';
    const heading = model.authDenied ? 'Session authorization required' : 'Step unavailable';
    return `
    <main class="dash narrow" data-step-detail-view aria-label="Step detail">
      <nav class="crumbs" aria-label="Breadcrumb"><a href="/steps" data-steps-back>Steps</a><span>/</span><b>${C.esc(stepId || 'Step')}</b></nav>
      ${staleHtml}
      <section class="panel" data-step-unavailable="1">
        <div class="empty"><span class="eg t-${tone}">${C.sg(tone)}</span><b>${C.esc(heading)}</b><span>${C.esc(model.staleNotice)}</span><button type="button" class="btn sm" data-work-refresh>Refresh</button></div>
      </section>
    </main>`;
  }

  const step = stepId ? model.allStepsById.get(stepId) || null : null;
  const taskHit = !step ? resolveTaskSlug(model.taskRead, stepId) : null;
  if (taskHit) return renderTaskPageMarkup(model, stepId, taskHit, { staleHtml });
  if (!step) {
    return `
    <main class="dash narrow" data-step-detail-view aria-label="Step detail">
      <nav class="crumbs" aria-label="Breadcrumb"><a href="/steps" data-steps-back>Steps</a><span>/</span><b>${C.esc(stepId || 'Missing step')}</b></nav>
      ${staleHtml}
      <section class="panel" data-step-missing="1">
        <div class="empty"><span class="eg">·</span><b>Step no longer on the board</b><span>This step is not in the current Workboard read.</span><a class="btn sm" href="/steps" data-steps-back>Back to Steps</a></div>
      </section>
    </main>`;
  }

  const crumb = breadcrumbLabelForStep(step);
  const isWaiting = step.status === 'open' && Boolean(step.blocker);
  const isSettled = step.status === 'done' || step.status === 'dropped';
  const kindLabel = isSettled ? (step.status === 'done' ? 'Settled step' : 'Dropped step')
    : !model.current ? 'Last read step'
      : isWaiting ? 'Waiting step' : 'Owner step';
  const headerGlyph = isSettled ? C.sg('ok')
    : !model.current ? C.sg('neutral')
      : isWaiting ? C.sg('queued') : '<i class="sg t-warn g-warn" aria-hidden="true"></i>';
  const askedBy = step.from ? C.rmR(C.raw(C.kindInline('steps', formatAskedBy(step.from).replace(/^Asked by /, 'asked by ')))) : '';
  const whenMs = isSettled && Number.isFinite(step.updatedMs) ? step.updatedMs : step.createdMs;
  const when = Number.isFinite(whenMs) ? chinaWhen(whenMs, model.nowMs) : '';

  const contextBits = [
    isWaiting && `Waiting on: ${step.blocker}`,
    step.why && step.why,
    step.notes && step.notes,
  ].filter(Boolean);
  const contextHtml = contextBits.length
    ? `<p class="step-context">${C.esc(contextBits.join(' · '))}</p>`
    : '';

  // Copy uses the text already displayed, even when the Workboard read is stale.
  const hideCopy = isSettled || isWaiting;
  const partsHtml = step.parts.length
    ? renderStepParts(step.parts, { focusPrefix: stableFocusKey('step', step.id), disarmed: copyDisarmed, hideCopy })
    : `<p class="step-context">No typed parts recorded for this step.</p>`;

  const issueNum = /^(\d+)-/.exec(step.id)?.[1] || '';
  const matchedTask = model.stuck && issueNum ? model.stuck.find(t => t.slug === issueNum) || null : null;
  const briefHtml = matchedTask ? renderTaskBrief(matchedTask) : '';

  return `
  <main class="dash narrow" data-step-detail-view aria-label="Step detail">
    <nav class="crumbs" aria-label="Breadcrumb"><a href="/steps" data-steps-back>Steps</a><span>/</span><b>${C.esc(crumb)}</b></nav>
    ${staleHtml}
    <section class="panel" data-d32-group="stepdetail" data-step-id="${C.esc(step.id)}" data-step-status="${C.esc(step.status)}">
      <div class="panel-hd"><span class="hd-l"><span>${headerGlyph} ${C.esc(kindLabel)}</span></span><span class="hd-r">${askedBy}${when ? `<span class="wt-when">${C.esc(when)}</span>` : ''}</span></div>
      <div class="panel-body"><h2 class="step-title">${C.iss(step.title)}</h2>${contextHtml}${partsHtml}</div>
    </section>${briefHtml}
  </main>
  <span class="vh" role="status" aria-live="polite" aria-atomic="true" data-copy-status></span>`;
}

// Task page /steps/<task> (#855): one issue row, matched by its exact Workboard identity.
function renderTaskPageMarkup(model, slug, hit, { staleHtml }) {
  const C = ui();
  const crumb = hit.kind === 'task' ? hit.task.id : `#${hit.number || slug}`;
  let body;
  if (hit.kind === 'task') {
    body = renderTaskBody(hit.task, { current: model.current, nowMs: model.nowMs });
  } else if (hit.kind === 'ambiguous') {
    const links = hit.tasks.map(t => `<a class="btn sm" href="${C.url('/steps/' + encodeURIComponent(t.slug))}" data-step-nav="${C.esc(t.slug)}" data-task-choice="${C.esc(t.rowId)}">${C.esc(`${t.repo} ${t.id}`)}</a>`).join('');
    body = `<section class="panel" data-task-ambiguous="1">
      <div class="empty"><span class="eg">·</span><b>${C.esc(`More than one task is #${hit.tasks[0]?.number ?? slug}`)}</b><span>Choose the project.</span>${links}</div>
    </section>`;
  } else {
    const why = !model.taskRead?.available ? 'Task timelines are not in this Workboard read.'
      : hit.partial ? 'This read left some work out to fit; the task may return on the next read.'
        : 'This task is not on the Workboard now.';
    body = `<section class="panel" data-task-missing="1">
      <div class="empty"><span class="eg">·</span><b>Task not in this read</b><span>${C.esc(why)}</span><a class="btn sm" href="/steps" data-steps-back>Back to Steps</a></div>
    </section>`;
  }
  return `
  <main class="dash task-dash" data-step-detail-view data-task-view aria-label="Task">
    <nav class="crumbs" aria-label="Breadcrumb"><a href="/steps" data-steps-back>Steps</a><span>/</span><b>${C.iss(crumb)}</b></nav>
    ${staleHtml}${body}
  </main>
  <span class="vh" role="status" aria-live="polite" aria-atomic="true" data-copy-status></span>`;
}

function taskTopBarStatus(model, slug) {
  const hit = resolveTaskSlug(model.taskRead, slug);
  if (!hit) return null;
  if (hit.kind !== 'task') return { status: 'Task · not found', tone: 'warn' };
  const t = hit.task;
  return { status: t.total > 0 ? `Task · ${fmtTaskMin(t.total)} so far` : 'Task · no stage times', tone: 'ok' };
}

function fmtTaskMin(m) {
  const n = Math.max(0, Math.round(m));
  return n >= 60 ? `${Math.floor(n / 60)}h ${String(n % 60).padStart(2, '0')}m` : `${n}m`;
}

// ---- Live DOM controller (shared by steps-page and step-detail mounts) ----

function captureFocus(element) {
  const active = document.activeElement;
  if (!active || !element.contains(active)) return null;
  const focusId = active.getAttribute('data-focus-id') || null;
  const card = active.closest('.wait-card');
  const cards = card ? [...element.querySelectorAll('.wait-card')] : [];
  return { focusId, waitIndex: card ? cards.indexOf(card) : -1 };
}

function restoreFocus(element, saved) {
  if (!saved) return;
  if (saved.focusId) {
    const target = [...element.querySelectorAll('[data-focus-id]')].find(el => el.dataset.focusId === saved.focusId);
    if (target && !target.disabled && typeof target.focus === 'function') {
      target.focus({ preventScroll: true });
      return;
    }
  }
  if (saved.waitIndex >= 0) {
    const cards = [...element.querySelectorAll('.wait-card')];
    const fallbackCard = cards.length ? cards[Math.min(saved.waitIndex, cards.length - 1)] : null;
    const action = fallbackCard?.querySelector('a.brand-btn, button.brand-btn:not([disabled]), a.wait-act')
      || element.querySelector('[data-recent-answers] > summary')
      || element.querySelector('[data-work-refresh]');
    if (action && typeof action.focus === 'function') {
      action.focus({ preventScroll: true });
    }
  }
}

export function mountSteps(element) {
  const csrf = (document.querySelector('meta[name="om-csrf"]') || {}).content || '';
  const page = element.closest('.page');

  const uiState = {
    stepId: stepIdFromLocation(),
    landedSlug: landedSlugFromLocation(),
    recentAnswersOpen: false,
  };

  let lastModel = null;
  let expiryTimer = null;
  let copyNeedsReauthorization = false;
  let lastRouteKey = routeKeyFromLocation();
  let arrivalSeq = uiState.landedSlug || uiState.stepId ? 1 : 0;
  let completedArrivalSeq = 0;
  let activeArrival = arrivalSeq ? { seq: arrivalSeq, slug: '', startedAtMs: 0, scrolled: false } : null;

  const armArrival = hasTarget => {
    if (hasTarget) {
      arrivalSeq += 1;
      activeArrival = { seq: arrivalSeq, slug: '', startedAtMs: 0, scrolled: false };
    } else {
      completedArrivalSeq = arrivalSeq;
      activeArrival = null;
    }
  };

  const clearExpiryTimer = () => {
    if (expiryTimer !== null) {
      clearTimeout(expiryTimer);
      expiryTimer = null;
    }
  };

  const resolveRoute = model => {
    if (uiState.stepId) {
      if (model && !model.unavailable && !model.allStepsById.has(uiState.stepId)
          && model.waitingItems.some(item => item.kind === 'card' && item.slug === uiState.stepId)) {
        return { mode: 'list', stepId: '', landedSlug: uiState.stepId };
      }
      return { mode: 'detail', stepId: uiState.stepId, landedSlug: '' };
    }
    return { mode: 'list', stepId: '', landedSlug: uiState.landedSlug || '' };
  };

  const navigateInPage = nextHref => {
    try {
      const parsed = new URL(nextHref, window.location.origin);
      if (parsed.origin !== window.location.origin) return false;
      if (parsed.pathname !== '/steps' && !STEP_DETAIL_PATH_RE.test(parsed.pathname) && !STEP_CARD_PATH_RE.test(parsed.pathname)) return false;
      const target = parsed.pathname + parsed.search + parsed.hash;
      if (target !== window.location.pathname + window.location.search + window.location.hash) {
        window.history.pushState(null, '', target);
      }
      lastRouteKey = routeKeyFromLocation(parsed);
      uiState.stepId = stepIdFromLocation(parsed);
      uiState.landedSlug = landedSlugFromLocation(parsed);
      armArrival(Boolean(uiState.landedSlug || uiState.stepId));
      if (lastModel) draw(lastModel, reader.getState(), { preserveFocus: false });
      return true;
    } catch {
      return false;
    }
  };

  bindWorkTopBar(page, {
    getState: () => lastModel,
    isConnected: () => element.isConnected,
    onInboxLink: (href, e) => {
      if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return false;
      if (navigateInPage(href)) {
        e.preventDefault();
        return true;
      }
      return false;
    },
  });

  const topBarMeta = (model, readerState) => {
    if (readerState.authDenied) {
      return { subject: 'steps', status: 'Session expired', tone: 'danger' };
    }
    if ((readerState.boardInFlight || readerState.answersInFlight) && model && !model.unavailable) {
      return { subject: 'steps', status: 'Updating…', tone: 'warn' };
    }
    if (readerState.boardState === 'transient_error') {
      const label = readerState.lastGoodClock ? `last read ${readerState.lastGoodClock}` : 'Read failed';
      return { subject: 'steps', status: label, tone: 'danger' };
    }
    if (model && !model.unavailable && model.current) {
      const route = resolveRoute(model);
      if (route.mode === 'detail') {
        const step = model.allStepsById.get(route.stepId);
        if (step) {
          const crumb = breadcrumbLabelForStep(step);
          return {
            subject: 'steps',
            status: `Step · ${crumb}`,
            tone: step.status === 'open' ? 'warn' : 'ok',
          };
        }
        const task = taskTopBarStatus(model, uiState.stepId);
        if (task) return { subject: 'steps', ...task };
        return { subject: 'steps', status: 'Step · not found', tone: 'warn' };
      }
      if (!model.waitingItems.length) {
        return { subject: 'steps', status: `updated ${model.nowClock} · no open steps`, tone: 'ok' };
      }
      const oldest = Number.isFinite(model.oldestWaitingMs) ? chinaWhen(model.oldestWaitingMs, model.nowMs) : '';
      const status = oldest ? `updated ${model.nowClock} · oldest step ${oldest}` : `updated ${model.nowClock}`;
      return { subject: 'steps', status, tone: 'ok' };
    }
    if (model && !model.unavailable && !model.current) {
      const label = readerState.lastGoodClock ? `last read ${readerState.lastGoodClock}` : 'stale read';
      return { subject: 'steps', status: label, tone: 'warn' };
    }
    return { subject: 'steps', status: 'not read', tone: 'warn' };
  };

  const syncBar = (model, readerState = reader.getState()) => {
    const meta = topBarMeta(model, readerState);
    syncWorkTopBar(element, {
      ...meta,
      working: model && !model.unavailable && model.current && model.hasAgents ? model.workingAgents : null,
      inbox: model ? model.inbox : { cards: [], posts: [] },
      atMs: model ? model.nowMs : Date.now(),
      authDenied: readerState.authDenied,
      unavailable: !model || model.unavailable,
      readerState,
    });
  };

  const scheduleNextExpiry = model => {
    clearExpiryTimer();
    if (!model || model.unavailable || model.actionsDisarmed || reader.isAuthDenied()) return;
    const now = Date.now();
    let earliest = Infinity;
    if (Number.isFinite(model.cards.telegramUntilMs)) earliest = Math.min(earliest, model.cards.telegramUntilMs);
    for (const card of model.cards.cards) {
      if (Number.isFinite(card.expiresAtMs)) earliest = Math.min(earliest, card.expiresAtMs);
    }
    for (const item of model.cards.failed || []) {
      if (Number.isFinite(item.expiresAtMs)) earliest = Math.min(earliest, item.expiresAtMs);
    }
    if (!Number.isFinite(earliest)) return;
    const delay = Math.max(0, earliest - now);
    if (delay > REFRESH_MS + 5000) return;
    expiryTimer = setTimeout(() => {
      expiryTimer = null;
      if (!element.isConnected || reader.isAuthDenied() || !reader.getState().boardPayload) return;
      reproject(Date.now());
    }, delay + 25);
  };

  const draw = (model, readerState = reader.getState(), { preserveFocus = true } = {}) => {
    const savedFocus = preserveFocus && lastModel ? captureFocus(element) : null;
    const prevScrollEl = preserveFocus && lastModel ? element.querySelector('[data-land-scroll]') : null;
    const savedScroll = prevScrollEl && typeof prevScrollEl.scrollTop === 'number'
      ? { top: prevScrollEl.scrollTop, left: typeof prevScrollEl.scrollLeft === 'number' ? prevScrollEl.scrollLeft : 0 }
      : null;
    lastModel = model;
    syncBar(model, readerState);
    const now = Date.now();
    const route = resolveRoute(model);
    const pendingNewArrival = route.mode === 'list' && Boolean(route.landedSlug)
      && Boolean(activeArrival && activeArrival.seq === arrivalSeq && !activeArrival.scrolled);
    const ongoingElapsed = route.mode === 'list' && Boolean(route.landedSlug)
      && Boolean(activeArrival && activeArrival.scrolled && activeArrival.slug === route.landedSlug)
      ? Math.max(0, now - activeArrival.startedAtMs)
      : Infinity;
    const pulseActive = pendingNewArrival || ongoingElapsed < ARRIVAL_PULSE_MS;
    const markup = route.mode === 'detail'
      ? renderStepDetailMarkup(model, route.stepId, { copyDisarmed: copyNeedsReauthorization })
      : renderStepsListMarkup(model, { ...uiState, landedSlug: route.landedSlug, arrivedPulse: pulseActive });
    replaceWithCssom(element, markup);
    globalThis.CESite.patchWorkTabsInPlace(element, 'steps', model.tabs);
    element.removeAttribute('aria-busy');
    if (savedScroll && route.mode === 'list') {
      const nextScrollEl = element.querySelector('[data-land-scroll]');
      if (nextScrollEl) {
        nextScrollEl.scrollTop = savedScroll.top;
        nextScrollEl.scrollLeft = savedScroll.left;
      }
    }
    if (savedFocus) restoreFocus(element, savedFocus);
    if (route.mode === 'list' && route.landedSlug) {
      const landed = element.querySelector(`#step-${CSS.escape ? CSS.escape(route.landedSlug) : route.landedSlug}`);
      if (landed) {
        if (pendingNewArrival) {
          activeArrival = { seq: arrivalSeq, slug: route.landedSlug, startedAtMs: now, scrolled: true };
          completedArrivalSeq = arrivalSeq;
          if (typeof landed.scrollIntoView === 'function') {
            landed.scrollIntoView({ block: 'nearest' });
          }
        } else if (ongoingElapsed > 0 && ongoingElapsed < ARRIVAL_PULSE_MS && landed.style) {
          landed.style.setProperty('animation-delay', `-${Math.round(ongoingElapsed)}ms`);
        }
      }
    }
    scheduleNextExpiry(model);
  };

  const reproject = (nowMs = Date.now(), state = reader.getState()) => {
    if (state.boardState === 'ok' && state.answersState === 'ok') copyNeedsReauthorization = false;
    if (state.authDenied) {
      clearExpiryTimer();
      draw(buildStepsModel(null, null, nowMs, { authDenied: true, lastGoodClock: state.lastGoodClock }), state);
      return;
    }
    if (!state.boardPayload) {
      draw(buildStepsModel(null, null, nowMs, { readFailed: state.readFailed, lastGoodClock: state.lastGoodClock }), state);
      return;
    }
    draw(buildStepsModel(state.boardPayload, state.answersPayload, nowMs, {
      readFailed: state.readFailed,
      answersFailed: state.answersFailed,
      answersPending: state.needsFreshAnswers,
      lastGoodClock: state.lastGoodClock,
    }), state);
  };

  const scrubPrivateDomForPageHide = () => {
    copyNeedsReauthorization = true;
    clearExpiryTimer();
    closeWorkInbox(page);
    if (lastModel) lastModel.actionsDisarmed = true;
    const ansEl = element.querySelector('[data-recent-answers]');
    if (ansEl) {
      ansEl.open = false;
      const list = ansEl.querySelector('.ans-list');
      if (list && typeof window.CESite?.nodes === 'function') {
        list.replaceChildren(window.CESite.nodes('<div class="ans-row"><span class="at">—</span><span>Reauthorizing…</span><span class="ans-a"></span></div>'));
      }
    }
    for (const btn of element.querySelectorAll('[data-step-copy]')) {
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
      if (lastModel && !lastModel.unavailable) syncBar(lastModel, state);
    },
    onPageHide: scrubPrivateDomForPageHide,
  });

  // Delegated interactions: in-page /steps <-> /steps/<id> nav, Telegram click guard, Copy button.
  element.addEventListener('click', e => {
    const target = e.target.closest ? e.target : e.target.parentElement;
    if (!target) return;

    if (target.closest('[data-work-refresh]')) {
      reader.refresh({ forceFresh: true });
      return;
    }

    const navLink = target.closest('a[data-step-nav], a[data-steps-back]')
      || ((uiState.stepId || uiState.landedSlug) && target.closest('.sub-bar a[href="/steps"]'));
    if (navLink && !e.defaultPrevented && e.button === 0 && !e.metaKey && !e.ctrlKey && !e.shiftKey && !e.altKey) {
      if (navigateInPage(navLink.getAttribute('href') || '/steps')) {
        e.preventDefault();
        return;
      }
    }

    const tgLink = target.closest('.brand-btn[data-identity="telegram"]');
    if (tgLink) {
      const now = Date.now();
      const cardExpires = Number(tgLink.dataset.cardExpires || tgLink.closest('[data-card-expires]')?.dataset.cardExpires || 0);
      const botUntil = lastModel?.cards?.telegramUntilMs;
      const expired = (cardExpires > 0 && now >= cardExpires) || (Number.isFinite(botUntil) && now >= botUntil);
      const state = reader.getState();
      if (state.authDenied || !lastModel || lastModel.actionsDisarmed || state.boardState !== 'ok' || expired) {
        e.preventDefault();
        reproject(now);
      }
      return;
    }

    const copyBtn = target.closest('[data-step-copy]');
    if (copyBtn) {
      const state = reader.getState();
      if (copyBtn.disabled || state.authDenied || copyNeedsReauthorization) {
        e.preventDefault();
        return;
      }
      const box = copyBtn.closest('[data-part]');
      if (!box || box.hasAttribute('data-typed-word')) return;
      const source = box.querySelector('[data-step-copy-text]');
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
    if (det && det.tagName === 'DETAILS' && det.hasAttribute('data-recent-answers')) {
      uiState.recentAnswersOpen = det.open;
    }
  }, true);

  const onRoute = () => {
    if (!element.isConnected) return;
    const nextRouteKey = routeKeyFromLocation();
    if (nextRouteKey === lastRouteKey) return;
    lastRouteKey = nextRouteKey;
    uiState.stepId = stepIdFromLocation();
    uiState.landedSlug = landedSlugFromLocation();
    armArrival(Boolean(uiState.landedSlug || uiState.stepId));
    closeWorkInbox(page);
    if (lastModel) draw(lastModel, reader.getState(), { preserveFocus: false });
  };
  window.addEventListener('popstate', onRoute);
  window.addEventListener('hashchange', onRoute);

  const onPageHide = () => {
    if (!element.isConnected) return;
    reader.evictForPageHide();
  };
  const onPageShow = event => {
    if (!element.isConnected) return;
    if (event?.persisted) copyNeedsReauthorization = true;
    reader.handlePageShow(event);
  };
  window.addEventListener('pagehide', onPageHide);
  window.addEventListener('pageshow', onPageShow);

  const timer = setInterval(() => {
    if (!element.isConnected) {
      clearInterval(timer);
      clearExpiryTimer();
      reader.dispose();
      window.removeEventListener('popstate', onRoute);
      window.removeEventListener('hashchange', onRoute);
      window.removeEventListener('pagehide', onPageHide);
      window.removeEventListener('pageshow', onPageShow);
      return;
    }
    if (!document.hidden && !reader.isAuthDenied()) reader.refresh();
  }, REFRESH_MS);

  return reader.refresh();
}

if (typeof window !== 'undefined' && window.CESite && typeof window.CESite.mount === 'function') {
  window.CESite.mount('steps-page', mountSteps);
  window.CESite.mount('step-detail', mountSteps);
}
