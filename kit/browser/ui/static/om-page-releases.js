// Releases page adapter on the carried v3.2.4 template (#790 R1, R3, R6; BUILD-FIDELITY §1.4, §2.5, §7).
// Reads only /api/om?view=board and /api/om?view=answers through om-work-read.js.
// Zero banned HTML sinks; all HTML reaches the page only through CESite.nodes().

import {
  calendarTime,
  MAX_ROWS,
  MAX_TEXT,
  REFRESH_MS,
  buildInstallSeries,
  chinaClock,
  chinaDay,
  chinaWhen,
  cleanReleaseVersion,
  cleanText,
  collectCeReleaseEvidence,
  computeOnTrain,
  createWorkReader,
  fmtShortDate,
  formatShippedSummary,
  isDayKey,
  isLegacyIssueLabel,
  isObj,
  isValidReleaseVersion,
  parseMs,
  renderReleaseQueue,
  parseReleaseVersionPath,
  plural,
  releaseDetailHref,
  renderShippedBarChart,
  replaceWithCssom,
  stableFocusKey,
  versionCmp,
  zoneLabel,
} from './om-work-read.js';

import {
  bindWorkTopBar,
  closeWorkInbox,
  extractBoardWorkState,
  syncWorkTopBar,
} from './om-work-pages.js';

const ISSUE_LINK_RE = /^(pod|[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+)?#([1-9][0-9]*)$/i;
const DISPLAY_ISSUE_RE = /^#[1-9][0-9]*\s+\([^)]+\)$/;
const PRODUCT_TO_REPO = new Map([
  ['OS', 'os'],
  ['Pod', 'pod'],
  ['Orca', 'orca'],
]);
const ALLOWED_GIT_SYMS = new Set(['delivered', 'closed', 'merge', 'unmerged']);
const ALLOWED_TONES = new Set(['ok', 'info', 'warn', 'danger', 'neutral']);
export function releaseVersionFromLocation(loc = window.location) {
  const path = typeof loc?.pathname === 'string' ? loc.pathname : '';
  return parseReleaseVersionPath(path);
}

const ui = () => globalThis.CEUI;

function repoNameFor(row) {
  const repo = cleanText(row.repo, 80);
  if (repo) return repo;
  const product = cleanText(row.product, 80);
  return PRODUCT_TO_REPO.get(product) || product || 'os';
}

function validateWhere(raw) {
  if (!isObj(raw)) return null;
  const word = cleanText(raw.word, 60);
  if (!word) return null;
  if (typeof raw.git === 'string' && ALLOWED_GIT_SYMS.has(raw.git)) {
    return { git: raw.git, word, done: raw.done === true };
  }
  if (typeof raw.tone === 'string' && ALLOWED_TONES.has(raw.tone)) {
    return { tone: raw.tone, word };
  }
  return null;
}

function validHostFact(raw) {
  if (!isObj(raw)) return null;
  const version = cleanReleaseVersion(raw.version);
  if (!version) return null;
  const state = raw.state === 'verified' || raw.state === 'observed' ? raw.state : 'unknown';
  if (state === 'unknown') return null;
  const atMs = parseMs(raw.at);
  const date = isDayKey(raw.date) ? raw.date : '';
  return {
    version,
    state,
    atMs,
    date,
    commit: state === 'verified' ? cleanText(raw.commit, 80) : '',
    tree: state === 'verified' ? cleanText(raw.tree, 80) : '',
    manifest: state === 'verified' ? cleanText(raw.manifest_digest, 80) : '',
    record: cleanText(raw.record, 80),
    source: cleanText(raw.source, 80),
  };
}

function validateReceipts(raw) {
  if (!Array.isArray(raw)) return [];
  const out = [];
  for (const item of raw.slice(0, MAX_ROWS)) {
    if (!isObj(item) || item.state !== 'verified') continue;
    const version = cleanReleaseVersion(item.version);
    if (!version) continue;
    out.push({
      version,
      date: isDayKey(item.date) ? item.date : '',
      record: cleanText(item.record, 80),
      source: cleanText(item.source, 80),
      commit: cleanText(item.commit, 80),
      manifest: cleanText(item.manifest_digest, 80),
    });
  }
  return out;
}

export function classifyIssueRef(rawRef) {
  if (typeof rawRef !== 'string') return null;
  const ref = rawRef.trim();
  if (!ref) return null;
  // Reject control characters or unpaired surrogates from links; draw cleaned plain text instead (a2.5).
  const safeText = cleanText(ref, MAX_TEXT) || ref.replace(/[\x00-\x1f\x7f\x85\u2028\u2029]/g, '').slice(0, MAX_TEXT);
  if (!safeText) return null;
  if (DISPLAY_ISSUE_RE.test(safeText) && safeText.length <= 160) {
    return { kind: 'display', text: safeText };
  }
  const match = safeText.length <= 80 ? ISSUE_LINK_RE.exec(safeText) : null;
  if (match) {
    const [, project, num] = match;
    const repo = !project ? 'j3w1/os' : project.toLowerCase() === 'pod' ? 'j3w1/pod' : project;
    const parts = repo.split('/');
    if (parts.length === 2 && parts.every(p => p && p !== '.' && p !== '..')) {
      return { kind: 'link', text: safeText, href: `https://github.com/${repo}/issues/${num}` };
    }
  }
  // Refused by link checks: drawn safely as text without dropping the row or its other refs (a2.5).
  return { kind: 'text', text: safeText };
}

function normalizeIssues(row) {
  const out = [];
  if (Array.isArray(row.issues)) {
    for (const item of row.issues) {
      const parsed = classifyIssueRef(item);
      if (parsed) out.push(parsed);
    }
  } else if (typeof row.issue === 'string' && row.issue.trim()) {
    const parsed = classifyIssueRef(row.issue);
    if (parsed) out.push(parsed);
  }
  return out;
}

function rowWhereMark(row, { dev, edge, devReceipts, edgeReceipts, current }) {
  const explicit = validateWhere(row.where);
  if (explicit) {
    if (!current && explicit.done) return { git: explicit.git, word: explicit.word, done: false };
    return explicit;
  }
  const version = cleanReleaseVersion(row.version);
  const isCe = row.product === 'OS' || repoNameFor(row) === 'os';
  if (current) {
    const devVerified = isCe
      ? Boolean(dev && dev.state === 'verified' && dev.version === version)
      : row.dev === 'now';
    if (devVerified) {
      return { git: 'delivered', word: 'dev now', done: true };
    }
    const edgeVerified = isCe
      ? Boolean(edge && edge.state === 'verified' && edge.version === version)
      : row.edge === 'now';
    if (edgeVerified) {
      return { tone: 'info', word: 'edge now' };
    }
  }
  if (row.dev === 'earlier' || (isCe && devReceipts.some(r => r.version === version))) {
    return { git: 'closed', word: 'dev earlier' };
  }
  if (row.edge === 'earlier' || (isCe && edgeReceipts.some(r => r.version === version))) {
    return { git: 'closed', word: 'edge earlier' };
  }
  if (row.publication === 'published') return { git: 'merge', word: 'shipped' };
  if (row.publication === 'prepared') return { git: 'merge', word: 'prepared' };
  return { git: 'merge', word: 'merged' };
}

function shortCommit(sha) {
  if (!sha) return '';
  return sha.length >= 7 ? sha.slice(0, 7) : sha;
}

// ---- Releases Model Builder (pure, exported for unit tests) ----

export function buildReleasesModel(boardPayload, answersPayload = null, nowMs = Date.now(), options = {}) {
  const { authDenied = false, readFailed = false, answersFailed = false, answersPending = false, lastGoodClock = '' } = options;
  const base = extractBoardWorkState(boardPayload, answersPayload, nowMs, {
    authDenied, readFailed, answersFailed, answersPending,
  });

  if (base.unavailable) {
    const notice = authDenied
      ? 'Session authorization is required. Sign in again to read Releases.'
      : 'Releases data is unavailable. Waiting for the next read.';
    return {
      ...base,
      nowMs,
      nowClock: chinaClock(nowMs),
      lastGoodClock,
      staleNotice: notice,
      train: {
        dev: null,
        edge: null,
        behind: null,
        devStatus: { tone: 'neutral', label: 'unavailable' },
        edgeStatus: { tone: 'neutral', label: 'unavailable' },
        linkTone: 'neutral',
        linkText: 'comparison unavailable',
        onTrain: { known: false, exact: false, status: 'unavailable', count: null, oldestAge: '', text: 'Publication status unavailable', kpiText: 'publication status unavailable' },
      },
      shipped: { days: [], total14: 0, lowerBound: false, today: 0, todayKnown: false, todayLowerBound: false, bestDay: 0, busiestIndex: -1 },
      todayTotal: 0,
      todayKnown: false,
      rows: [],
      historyRows: [],
      omittedCount: 0,
      hasCatalogGap: false,
      projects: [['All projects', '0']],
      catalogNotices: [],
      evidence: { dev: null, edge: null, devReceipts: [], edgeReceipts: [], gaps: [] },
    };
  }

  const { build, current } = base;
  const issueTitles = new Map();
  for (const work of Array.isArray(base.board?.work) ? base.board.work : []) {
    const match = /^([a-z0-9._-]+)(#[1-9][0-9]*)$/i.exec(work?.id || '');
    const title = cleanText(work?.title || work?.item, 160);
    if (!match || !title) continue;
    const repo = match[1].toLowerCase();
    const num = match[2];
    if (repo === 'os') issueTitles.set(num, title);
    issueTitles.set(`${repo}${num}`, title);
    const ghUser = globalThis.window?.CEUI?.deployment?.githubUser || '';
    if (ghUser) issueTitles.set(`${ghUser}/${repo}${num}`, title);
    if (repo === 'os' || repo === 'pod') issueTitles.set(`j3w1/${repo}${num}`, title);
  }
  const releaseObservation = current ? build : { ...build, stale: true };
  const history = isObj(build.release_history) ? build.release_history : null;
  const dev = validHostFact(history?.current?.dev);
  const edge = validHostFact(history?.current?.edge);
  const devReceipts = validateReceipts(history?.history?.dev);
  const edgeReceipts = validateReceipts(history?.history?.edge);

  const isCeRow = r => r.product === 'OS' || repoNameFor(r) === 'os';
  const catalogRows = Array.isArray(build.release_rows) ? build.release_rows.filter(isObj) : [];
  const historyNotes = Array.isArray(history?.notes)
    ? history.notes.filter(n => isObj(n) && cleanReleaseVersion(n.version) && isDayKey(n.date))
    : [];
  const catalogCeRows = catalogRows.filter(isCeRow);
  const hasCeCatalogRows = catalogCeRows.length > 0;
  const fallbackCeRows = hasCeCatalogRows
    ? []
    : historyNotes.map(n => ({ ...n, product: 'OS', repo: 'os' }));
  const ceRows = (hasCeCatalogRows ? catalogCeRows : fallbackCeRows)
    .filter(r => cleanReleaseVersion(r.version) && isDayKey(r.date));

  const ceEvidence = collectCeReleaseEvidence(releaseObservation, ceRows);
  const ceEvidenceByVer = new Map(ceEvidence.filter(r => r.version).map(r => [r.version, r]));
  const shipped = buildInstallSeries(releaseObservation, nowMs);
  const todayKey = chinaDay(nowMs);
  const todayTotal = shipped.today;
  const todayKnown = shipped.todayKnown;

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

  // Current host status labels: never show a fresh green mark when read failed/stale; never fabricate edge label (R1, a2.2).
  const staleTag = lastGoodClock ? `last read ${lastGoodClock}` : 'last read unavailable';
  const hostStatus = (fact, isEdge) => {
    if (!fact) return { tone: 'neutral', label: 'unavailable' };
    if (!current) return { tone: 'neutral', label: staleTag };
    if (fact.state === 'verified') {
      const whenLabel = Number.isFinite(fact.atMs)
        ? `installed ${chinaWhen(fact.atMs, nowMs)}`
        : fact.date
          ? `installed ${fact.date === todayKey ? 'today' : fmtShortDate.format(calendarTime(fact.date))}`
          : 'verified install';
      return { tone: isEdge && behind > 0 ? 'info' : 'ok', label: whenLabel };
    }
    return { tone: 'info', label: 'VERSION observed' };
  };

  const devStatus = hostStatus(dev, false);
  const edgeStatus = hostStatus(edge, true);
  let linkTone = 'neutral';
  let linkText = 'comparison unavailable';
  if (behind !== null) {
    if (behind > 0) {
      linkTone = 'warn';
      linkText = `${plural(behind, 'release')} apart`;
    } else {
      linkTone = current ? 'ok' : 'neutral';
      linkText = 'up to date';
    }
  }

  const onTrain = computeOnTrain(ceRows, releaseObservation, nowMs);

  // Every row the board carries: catalog rows, falling back to dated OS release notes when OS catalog rows are absent.
  const normalizeRow = raw => {
    const version = cleanReleaseVersion(raw.version);
    if (!version) return null;
    const project = repoNameFor(raw);
    const date = isDayKey(raw.date) ? raw.date : '';
    const atMs = parseMs(raw.at);
    const when = cleanText(raw.when, 40)
      || (Number.isFinite(atMs)
        ? chinaWhen(atMs, nowMs)
        : date
          ? (date === todayKey ? 'today' : fmtShortDate.format(calendarTime(date)))
          : '');
    const ceRow = isCeRow(raw);
    const title = cleanText(raw.title, MAX_TEXT);
    const summary = cleanText(raw.summary, MAX_TEXT);
    const rowIssueNames = isObj(raw.issue_names) ? raw.issue_names : null;
    const issues = normalizeIssues(raw).map(ref => {
      if (ref.kind !== 'link') return ref;
      const direct = rowIssueNames && typeof rowIssueNames[ref.text] === 'string'
        ? cleanText(rowIssueNames[ref.text], 160) : '';
      const number = ceRow ? /^(?:j3w1\/os|os)?(#[1-9][0-9]*)$/i.exec(ref.text)?.[1] : null;
      const byNum = number && rowIssueNames && typeof rowIssueNames[number] === 'string'
        ? cleanText(rowIssueNames[number], 160) : '';
      const fromWork = number ? (issueTitles.get(number) || '') : (issueTitles.get(ref.text.toLowerCase()) || '');
      const issueTitle = direct || byNum || fromWork;
      const shortRef = number || ref.text;
      if (issueTitle) return { ...ref, label: `${shortRef} (${issueTitle})` };
      return shortRef !== ref.text ? { ...ref, label: shortRef } : ref;
    });
    const hasUsableRefs = issues.some(ref => ref.kind === 'link' || ref.kind === 'display');
    const mergedRow = ceRow && ceEvidenceByVer.has(version)
      ? { ...raw, publication: ceEvidenceByVer.get(version).publication || raw.publication }
      : raw;
    const where = rowWhereMark(mergedRow, { dev, edge, devReceipts, edgeReceipts, current });
    const searchHaystack = [version, project, title, summary,
      ...issues.flatMap(ref => [ref.text, ref.label])].join(' ').toLowerCase();
    const rowTitle = title || (ceRow
      ? (hasUsableRefs ? '' : (isLegacyIssueLabel(summary) ? summary : 'OS release'))
      : (hasUsableRefs ? '' : summary || 'Summary unavailable.'));
    const publication = mergedRow.publication === "published" || mergedRow.publication === "prepared"
      ? mergedRow.publication : "";
    return {
      version,
      project,
      date,
      when,
      title: rowTitle,
      summary,
      issues,
      where,
      publication,
      searchHaystack,
    };
  };
  const sourceRows = hasCeCatalogRows ? catalogRows : [...catalogRows, ...fallbackCeRows];
  const rows = [];
  for (const raw of sourceRows) {
    const row = normalizeRow(raw);
    if (row) rows.push(row);
  }
  const historyRows = [];
  for (const n of historyNotes) {
    const version = cleanReleaseVersion(n.version);
    if (!isValidReleaseVersion(version)) continue;
    const row = normalizeRow({ ...n, product: 'OS', repo: 'os' });
    if (row) historyRows.push(row);
  }

  // Project filter options (D56: widest option sizes the trigger & listbox).
  const byProject = new Map();
  for (const r of rows) {
    byProject.set(r.project, (byProject.get(r.project) || 0) + 1);
  }
  const allCountLabel = todayKnown && todayTotal > 0
    ? `${shipped.todayLowerBound ? 'at least ' : ''}${todayTotal} today`
    : String(rows.length);
  const projects = [
    ['All projects', allCountLabel],
    ...[...byProject.entries()].map(([name, count]) => [name, String(count)]),
  ];

  // Writer-supplied catalogue omission / availability notices (R1, a2.3).
  const catalogNotices = [];
  const omitted = Number.isSafeInteger(build.release_rows_omitted) && build.release_rows_omitted > 0
    ? build.release_rows_omitted : 0;
  if (omitted > 0) {
    catalogNotices.push(`${plural(omitted, 'older release')} omitted to fit this read.`);
  }
  if (Array.isArray(build.gaps)) {
    for (const g of build.gaps) {
      const txt = cleanText(g, MAX_TEXT);
      if (txt && /release\s*(catalog|history|notes)/i.test(txt) && !catalogNotices.includes(txt)) {
        catalogNotices.push(txt);
      }
    }
  }
  const historyGaps = Array.isArray(history?.gaps)
    ? history.gaps.map(g => cleanText(g, MAX_TEXT)).filter(Boolean)
    : [];
  for (const g of historyGaps) {
    if (/release\s*(catalog|history|notes)/i.test(g) && !catalogNotices.includes(g)) {
      catalogNotices.push(g);
    }
  }
  if (!hasCeCatalogRows && fallbackCeRows.length > 0 && !catalogNotices.some(n => /release\s*(catalog|notes)/i.test(n))) {
    catalogNotices.push(
      catalogRows.length > 0
        ? 'Release catalog has no OS rows; showing dated OS release notes alongside installed tools.'
        : 'Release catalog unavailable; showing dated OS release notes.',
    );
  }

  let staleNotice = '';
  if (readFailed) {
    staleNotice = `Refresh failed. Showing the last read${lastGoodClock ? ` from ${lastGoodClock}` : ''}.`;
  } else if (!base.snapshotFresh) {
    staleNotice = `Showing a stale Workboard snapshot${lastGoodClock ? ` (last read ${lastGoodClock})` : ''}.`;
  }

  return {
    ...base,
    nowMs,
    nowClock: chinaClock(nowMs),
    lastGoodClock,
    releaseQueue: boardPayload?.board?.release_queue || boardPayload?.release_queue,
    staleNotice,
    train: {
      dev,
      edge,
      behind,
      devStatus,
      edgeStatus,
      linkTone,
      linkText,
      onTrain,
    },
    shipped,
    todayTotal,
    todayKnown,
    rows,
    historyRows,
    omittedCount: omitted,
    hasCatalogGap: omitted > 0 || catalogNotices.length > 0 || !current,
    projects,
    catalogNotices,
    evidence: {
      dev,
      edge,
      devReceipts,
      edgeReceipts,
      gaps: historyGaps,
    },
  };
}

// ---- Filtering (project + date + case-insensitive free-text search over all rows) ----

export function filterReleaseRows(rows, { project = 'All projects', date = '', query = '' } = {}) {
  const q = String(query || '').trim().toLowerCase();
  return rows.filter(r => {
    if (project && project !== 'All projects' && r.project !== project) return false;
    if (date && r.date !== date) return false;
    if (q && !r.searchHaystack.includes(q)) return false;
    return true;
  });
}

// ---- Renderers (pure markup builders using CEUI) ----

function renderWhereMark(w) {
  const C = ui();
  if (!w) return '';
  if (w.git) return C.gitSym(w.git, w.word, Boolean(w.done));
  return C.st(w.tone || 'neutral', w.word);
}

function renderIssueItem(ref, focusId = '') {
  const C = ui();
  if (ref.kind === 'link') {
    const focusAttr = focusId ? ` data-focus-id="${C.esc(focusId)}"` : '';
    return `<a class="rel-issue-link"${focusAttr} href="${C.url(ref.href)}" target="_blank" rel="noopener noreferrer"><span>${C.iss(ref.label || ref.text)}</span></a>`;
  }
  if (ref.kind === 'display') {
    return `<span class="t-m">${C.iss(ref.text)}</span>`;
  }
  return `<span class="t-m rel-issue-text" data-refused-ref="1">${C.esc(ref.text)}</span>`;
}

export function renderTrainBody(model) {
  const C = ui();
  const { train } = model;
  const devVer = train.dev ? train.dev.version : '—';
  const edgeVer = train.edge ? train.edge.version : '—';
  const otr = train.onTrain || { known: false, exact: false, status: 'unavailable', count: null, text: 'Publication status unavailable' };
  const otrAttr = !otr.known ? (otr.status || 'unavailable') : (otr.exact ? String(otr.count) : `${otr.count}+`);
  return `<div class="rel-train">
    <div class="rel-stop"><span class="rs-n">dev</span><span class="rs-v">${C.esc(devVer)}</span>${C.st(train.devStatus.tone, train.devStatus.label)}</div>
    <div class="rel-link"><i></i><span>${C.sg(train.linkTone)} ${C.esc(train.linkText)}</span><i></i></div>
    <div class="rel-stop"><span class="rs-n">edge</span><span class="rs-v">${C.esc(edgeVer)}</span>${C.st(train.edgeStatus.tone, train.edgeStatus.label)}</div>
  </div><p class="rel-on-train" data-on-train="${C.esc(otrAttr)}">${C.esc(otr.text)}</p>
  ${renderReleaseQueue(model.releaseQueue, C)}`;
}

export function renderChartHeaderTotal(model) {
  if (model.unavailable || !model.shipped.days.length) return 'unavailable';
  return formatShippedSummary(model.shipped);
}

export function renderChartBody(model, { numbersOpen = false } = {}) {
  const C = ui();
  if (model.unavailable || !model.shipped.days.length) {
    return `<div class="empty inline"><span class="eg">·</span><b>Release chart unavailable</b><span>Waiting for a Workboard read.</span></div>`;
  }
  return renderShippedBarChart(model.shipped, {
    id: 'shipped14d',
    caption: `Releases and installs per day, last ${model.shipped.days.length} days`,
    numbersOpen,
  });
}

export function renderReleaseList(model, filterState = {}) {
  const C = ui();
  if (model.unavailable) {
    return `<div class="empty inline" data-releases-unavailable="1"><span class="eg t-${model.authDenied ? 'danger' : 'warn'}">${C.sg(model.authDenied ? 'danger' : 'warn')}</span><b>${C.esc(model.authDenied ? 'Session authorization required' : 'Releases unavailable')}</b><span>${C.esc(model.staleNotice)}</span><button type="button" class="btn sm" data-work-refresh data-focus-id="rel-refresh">Refresh</button></div>`;
  }
  const filtered = filterReleaseRows(model.rows, filterState);
  if (!filtered.length) {
    const query = String(filterState.query || '').trim();
    if (query) {
      return `<div class="empty inline" data-releases-empty><span class="eg">·</span><b>No release matches “${C.esc(query)}”</b><span>The search looks at the version, the issue and the summary.</span></div>`;
    }
    const hasFilter = Boolean((filterState.project && filterState.project !== 'All projects')
      || filterState.date);
    return `<div class="empty inline" data-releases-empty><span class="eg">·</span><b>${C.esc(hasFilter ? 'No matching releases' : 'No releases in this read')}</b><span>${C.esc(hasFilter ? 'Clear the search, project, or date filter to restore the full list.' : 'Installed versions appear after the next verified update.')}</span></div>`;
  }
  const usedFocusIds = new Set();
  return filtered.map(r => {
    const issueHtml = ref => {
      if (ref.kind !== 'link') return renderIssueItem(ref);
      const base = stableFocusKey('rel-issue', `${r.project}:${r.version}:${ref.href}`);
      let fid = base;
      let n = 2;
      while (usedFocusIds.has(fid)) fid = `${base}:${n++}`;
      usedFocusIds.add(fid);
      return renderIssueItem(ref, fid);
    };
    const issuesHtml = r.issues.length
      ? (r.issues.length === 1 && r.issues[0].kind === 'display'
        ? issueHtml(r.issues[0])
        : `<span class="rel-issues">${r.issues.map(issueHtml).join('')}</span>`)
      : '';
    const rowHref = releaseDetailHref(r.version);
    const verHtml = rowHref
      ? `<a class="rel-row-link" href="${C.url(rowHref)}" data-release-nav="${C.esc(r.version)}" data-focus-id="${C.esc(stableFocusKey('rel-row', `${r.project}:${r.version}`))}"><span class="ver">${C.esc(r.version)}</span></a>`
      : `<span class="ver">${C.esc(r.version)}</span>`;
    const titleHtml = r.title ? `<span class="rel-row-title">${C.esc(r.title)}</span>` : "";
    const rowClass = rowHref ? 'data-row rel-row-clickable' : 'data-row';
    return `<div class="${rowClass}" data-release-row="${C.esc(r.version)}"><span class="wt-left">${verHtml}${C.repo(r.project)}${titleHtml}${issuesHtml}</span><span class="wt-left"><span class="wt-when">${C.esc(r.when)}</span>${renderWhereMark(r.where)}</span></div>`;
  }).join('');
}

export function renderEvidenceSummary(model) {
  const devVer = model.evidence.dev ? model.evidence.dev.version : '—';
  const edgeVer = model.evidence.edge ? model.evidence.edge.version : '—';
  return `dev ${devVer} · edge ${edgeVer}`;
}

export function renderEvidenceBody(model) {
  const C = ui();
  const { dev, edge, devReceipts, edgeReceipts, gaps } = model.evidence;
  const hostLine = fact => {
    if (!fact) return '—';
    const parts = [`<code>${C.esc(fact.version)}</code>`];
    if (fact.state === 'verified' && fact.commit) parts.push(`commit <code>${C.esc(shortCommit(fact.commit))}</code>`);
    else if (fact.state === 'observed') parts.push('VERSION observed');
    return parts.join(' · ');
  };
  const staleLine = !model.current && !model.unavailable
    ? `<p class="rel-evidence-note">${C.esc(model.lastGoodClock ? `Last read ${model.lastGoodClock}. Current state unavailable.` : 'Last successful read. Current state unavailable.')}</p>`
    : '';
  const allReceipts = [
    ...devReceipts.map(r => ({ host: 'dev', ...r })),
    ...edgeReceipts.map(r => ({ host: 'edge', ...r })),
  ];
  const receiptsHtml = allReceipts.length
    ? `<ol class="rel-receipt-list" data-releases-receipts>${allReceipts.map(r => {
      const bits = [r.host, r.date, r.record, r.commit ? `commit ${r.commit}` : '', r.manifest ? `manifest ${r.manifest}` : ''].filter(Boolean);
      return `<li><b>${C.esc(r.version)}</b> · ${C.esc(bits.join(' · '))}</li>`;
    }).join('')}</ol>`
    : '';
  const gapsHtml = gaps.length
    ? `<ul class="rel-receipt-list" data-releases-gaps>${gaps.map(g => `<li>${C.esc(g)}</li>`).join('')}</ul>`
    : '';
  return `${staleLine}<dl class="kv-grid"><dt>dev</dt><dd>${hostLine(dev)}</dd><dt>edge</dt><dd>${hostLine(edge)}</dd></dl>${receiptsHtml}${gapsHtml}`;
}

export function findReleaseDetailMatches(model, releaseVersion) {
  if (!model || !releaseVersion) return { matches: [], fromHistory: false };
  const catalogMatches = Array.isArray(model.rows)
    ? model.rows.filter(r => r.version === releaseVersion)
    : [];
  if (catalogMatches.length) return { matches: catalogMatches, fromHistory: false };
  const historyMatches = Array.isArray(model.historyRows)
    ? model.historyRows.filter(r => r.version === releaseVersion)
    : [];
  return { matches: historyMatches, fromHistory: historyMatches.length > 0 };
}

export function renderReleaseDetailMarkup(model, releaseVersion) {
  const C = ui();
  const staleHtml = model.staleNotice
    ? `<p class="rel-notice${model.authDenied ? ' is-danger' : ''}" role="status" data-releases-stale>${C.esc(model.staleNotice)}</p>`
    : '';
  const crumbs = `<nav class="crumbs" aria-label="Breadcrumb"><a href="/releases" data-releases-back>Releases</a><span>/</span><b>${C.esc(releaseVersion || 'Release')}</b></nav>`;

  if (model.unavailable) {
    const tone = model.authDenied ? 'danger' : 'warn';
    const heading = model.authDenied ? 'Session authorization required' : 'Release unavailable';
    return `    <main class="dash narrow" data-releases-view data-release-detail-view aria-label="Release detail">
      ${crumbs}
      ${staleHtml}
      <section class="panel" data-releases-unavailable="1">
        <div class="empty"><span class="eg t-${tone}">${C.sg(tone)}</span><b>${C.esc(heading)}</b><span>${C.esc(model.staleNotice)}</span><button type="button" class="btn sm" data-work-refresh>Refresh</button></div>
      </section>
    </main>`;
  }

  const { matches, fromHistory } = findReleaseDetailMatches(model, releaseVersion);
  if (!matches.length) {
    const snapshotLimited = !model.current || (model.omittedCount || 0) > 0 || Boolean(model.hasCatalogGap);
    if (snapshotLimited) {
      const detail = (model.omittedCount || 0) > 0
        ? `Release ${releaseVersion} was not included in this fitted Workboard read (${plural(model.omittedCount, 'older release')} omitted).`
        : !model.current
          ? `Release ${releaseVersion} is not in this stale Workboard read. Refresh to check the current catalog.`
          : `Release ${releaseVersion} is not in this partial Workboard read.`;
      return `      <main class="dash narrow" data-releases-view data-release-detail-view aria-label="Release detail">
        ${crumbs}
        ${staleHtml}
        <section class="panel" data-release-omitted="1">
          <div class="empty"><span class="eg t-warn">${C.sg('warn')}</span><b>Release not in this snapshot</b><span>${C.esc(detail)}</span><button type="button" class="btn sm" data-work-refresh>Refresh</button><a class="btn sm" href="/releases" data-releases-back>Back to Releases</a></div>
        </section>
      </main>`;
    }
    return `    <main class="dash narrow" data-releases-view data-release-detail-view aria-label="Release detail">
      ${crumbs}
      ${staleHtml}
      <section class="panel" data-release-missing="1">
        <div class="empty"><span class="eg">·</span><b>Release not found</b><span>${C.esc(`Release ${releaseVersion} is not in the current Workboard read.`)}</span><a class="btn sm" href="/releases" data-releases-back>Back to Releases</a></div>
      </section>
    </main>`;
  }

  const historyNoticeHtml = fromHistory
    ? `<p class="rel-notice" role="status" data-release-notes-fallback>Omitted from the fitted catalog; showing the retained OS release notes entry.</p>`
    : '';

  const panels = matches.map(r => {
    const pubLabel = r.publication === 'published' ? 'Shipped' : r.publication === 'prepared' ? 'Awaiting publication' : '';
    const whenText = [r.when, r.date && r.date !== r.when ? r.date : ''].filter(Boolean).join(' · ') || '—';
    const issuesHtml = r.issues.length
      ? `<span class="rel-issues">${r.issues.map(ref => renderIssueItem(ref)).join('')}</span>`
      : '';
    const isCe = r.project === 'os';
    const hostEvidence = [];
    if (isCe) {
      if (model.evidence.dev && model.evidence.dev.version === r.version) {
        const f = model.evidence.dev;
        const bits = [f.state === 'verified' ? 'verified' : 'VERSION observed', f.commit ? `commit ${shortCommit(f.commit)}` : ''].filter(Boolean);
        hostEvidence.push(`dev · ${bits.join(' · ')}`);
      }
      if (model.evidence.edge && model.evidence.edge.version === r.version) {
        const f = model.evidence.edge;
        const bits = [f.state === 'verified' ? 'verified' : 'VERSION observed', f.commit ? `commit ${shortCommit(f.commit)}` : ''].filter(Boolean);
        hostEvidence.push(`edge · ${bits.join(' · ')}`);
      }
      const receipts = [
        ...model.evidence.devReceipts.filter(x => x.version === r.version).map(x => ({ host: 'dev', ...x })),
        ...model.evidence.edgeReceipts.filter(x => x.version === r.version).map(x => ({ host: 'edge', ...x })),
      ];
      for (const rec of receipts) {
        const bits = [rec.host, rec.date, rec.record, rec.commit ? `commit ${shortCommit(rec.commit)}` : ''].filter(Boolean);
        hostEvidence.push(bits.join(' · '));
      }
    }
    const evidenceRow = hostEvidence.length
      ? `<dt>Machine evidence</dt><dd><ul class="rel-receipt-list" data-release-detail-evidence>${hostEvidence.map(line => `<li>${C.esc(line)}</li>`).join('')}</ul></dd>`
      : '';
    return `<section class="panel" data-release-detail="${C.esc(r.version)}" data-release-project="${C.esc(r.project)}">
      <div class="panel-hd"><span class="hd-l"><span class="ver">${C.esc(r.version)}</span> ${C.repo(r.project)}</span><span class="hd-r">${renderWhereMark(r.where)}</span></div>
      <div class="panel-body">
        <h2 class="rel-detail-title">${C.esc(r.summary || r.title || 'Release ' + r.version)}</h2>
        <dl class="kv-grid">
          <dt>Version</dt><dd><code>${C.esc(r.version)}</code></dd>
          <dt>Repository</dt><dd>${C.repo(r.project)}</dd>
          <dt>When</dt><dd>${C.esc(whenText)}</dd>
          ${pubLabel ? `<dt>Publication</dt><dd>${C.esc(pubLabel)}</dd>` : ''}
          ${issuesHtml ? `<dt>Issues</dt><dd>${issuesHtml}</dd>` : ''}
          ${evidenceRow}
        </dl>
      </div>
    </section>`;
  }).join('');

  return `  <main class="dash narrow" data-releases-view data-release-detail-view aria-label="Release detail">
    ${crumbs}
    ${staleHtml}
    ${historyNoticeHtml}
    ${panels}
    <div class="rel-detail-foot"><a class="btn sm" href="/releases" data-releases-back>All releases</a></div>
  </main>`;
}

export function renderReleasesShell(model, filterState = {}) {
  const C = ui();
  const selectedProject = model.projects.some(([name]) => name === filterState.project)
    ? filterState.project
    : 'All projects';
  const selectHtml = C.tSelect({
    id: 'lb-rel',
    label: 'Filter releases by project',
    listLabel: 'Project filter',
    value: selectedProject,
    open: Boolean(filterState.selectOpen),
    options: model.projects,
  });
  const dateHtml = C.datePicker({
    id: 'dt-rel',
    label: 'Filter releases by date',
    hideLabel: true,
    value: filterState.date || '',
    open: Boolean(filterState.dateOpen),
    typed: filterState.dateTyped || '',
    invalid: filterState.dateInvalid || '',
  });
  const searchHtml = `<span class="rel-search-wrap" data-releases-search><label class="vh" for="rel-search-q">Search releases</label><input class="inp rel-search-inp" id="rel-search-q" type="search" placeholder="Search releases" aria-label="Search releases" autocomplete="off" spellcheck="false" value="${C.esc(filterState.query || '')}"></span>`;
  const catalogNoticeHtml = model.catalogNotices.length
    ? `<p class="rel-panel-notice" role="status" data-releases-catalog-notice>${C.esc(model.catalogNotices.join(' '))}</p>`
    : '';
  const staleNoticeHtml = model.staleNotice
    ? `<p class="rel-notice${model.authDenied ? ' is-danger' : ''}" role="status" data-releases-stale>${C.esc(model.staleNotice)}</p>`
    : '';
  return `
  <main class="dash" data-releases-view aria-label="Releases">
    <div data-rel-stale-slot${staleNoticeHtml ? '' : ' hidden'}>${staleNoticeHtml}</div>
    <section class="panel" aria-label="Release status"><div class="panel-body rel-train-body" data-rel-train-slot>${renderTrainBody(model)}</div></section>
    <section class="panel" aria-label="Releases and installs per day" data-rel-chart><div class="panel-hd"><span class="hd-l">Releases and installs per day <span class="hd-n">last 14 days</span></span><span class="hd-r" data-releases-chart-total data-ship-summary>${C.esc(renderChartHeaderTotal(model))}</span></div><div class="panel-body" data-rel-chart-slot>${renderChartBody(model)}</div></section>
    <section class="panel" aria-label="What shipped"><div class="panel-hd"><span class="hd-l">What shipped <span class="hd-n">${C.esc(zoneLabel)} time</span></span><span class="hd-r">${searchHtml}${selectHtml}${dateHtml}</span></div><div data-rel-catalog-slot${catalogNoticeHtml ? '' : ' hidden'}>${catalogNoticeHtml}</div><div class="data-list" data-rel-list-slot>${renderReleaseList(model, filterState)}</div></section>
    <details id="evidence" class="disc fold-box" data-releases-evidence><summary><span>Machine evidence</span><span class="sum-r" data-rel-evidence-sum>${C.esc(renderEvidenceSummary(model))}</span></summary><div class="panel-body" data-rel-evidence-body>${renderEvidenceBody(model)}</div></details>
  </main>`;
}

// ---- Live DOM controller ----

function initialDateFromLocation() {
  try {
    const params = new URLSearchParams(window.location.search);
    if (params.get('today') === '1') return chinaDay(Date.now());
    const d = params.get('date') || '';
    return isDayKey(d) ? d : '';
  } catch {
    return '';
  }
}

export function mountReleases(element) {
  const C = ui();
  const site = window.CESite;
  const csrf = (document.querySelector('meta[name="om-csrf"]') || {}).content || '';
  const page = element.closest('.page');

  const filterState = {
    project: 'All projects',
    date: initialDateFromLocation(),
    query: '',
    selectOpen: false,
    dateOpen: false,
    dateTyped: '',
    dateInvalid: '',
  };

  let activeVersion = releaseVersionFromLocation();
  let lastModel = null;
  let shellMounted = false;
  let expiryTimer = null;

  const clearExpiryTimer = () => {
    if (expiryTimer !== null) {
      clearTimeout(expiryTimer);
      expiryTimer = null;
    }
  };

  const navigateInPage = nextHref => {
    try {
      const parsed = new URL(nextHref, window.location.origin);
      if (parsed.origin !== window.location.origin) return false;
      const nextVer = releaseVersionFromLocation(parsed);
      if (parsed.pathname !== '/releases' && !nextVer) return false;
      const target = parsed.pathname + parsed.search + parsed.hash;
      if (target !== window.location.pathname + window.location.search + window.location.hash) {
        window.history.pushState(null, '', target);
      }
      if (nextVer !== activeVersion) {
        activeVersion = nextVer;
        shellMounted = false;
      }
      if (lastModel) draw(lastModel, reader.getState());
      return true;
    } catch {
      return false;
    }
  };

  bindWorkTopBar(page, {
    getState: () => lastModel,
    isConnected: () => element.isConnected,
  });


  const topBarMeta = (model, readerState) => {
    if (readerState.authDenied) {
      return { subject: 'box', status: 'Session expired', tone: 'danger' };
    }
    if ((readerState.boardInFlight || readerState.answersInFlight) && model && !model.unavailable) {
      return { subject: 'box', status: 'Updating…', tone: 'warn' };
    }
    if (readerState.boardState === 'transient_error') {
      const label = readerState.lastGoodClock ? `last read ${readerState.lastGoodClock}` : 'Read failed';
      return { subject: 'box', status: label, tone: 'danger' };
    }
    if (model && !model.unavailable && model.current) {
      if (activeVersion) {
        const { matches } = findReleaseDetailMatches(model, activeVersion);
        const found = matches.length > 0;
        const limited = !model.current || (model.omittedCount || 0) > 0 || Boolean(model.hasCatalogGap);
        return {
          subject: 'box',
          status: found ? `Release · ${activeVersion}` : (limited ? 'Release · not in snapshot' : 'Release · not found'),
          tone: found ? 'ok' : 'warn',
        };
      }
      const devPart = model.train.dev ? ` · dev ${model.train.dev.version}` : '';
      const relPart = model.todayKnown === false
        ? 'no release data today'
        : `${model.shipped?.todayLowerBound ? 'at least ' : ''}${plural(model.todayTotal, 'release')} today`;
      return { subject: 'box', status: `${relPart}${devPart}`, tone: 'ok' };
    }
    if (model && !model.unavailable && !model.current) {
      const label = readerState.lastGoodClock ? `last read ${readerState.lastGoodClock}` : 'stale read';
      return { subject: 'box', status: label, tone: 'warn' };
    }
    return { subject: 'box', status: 'not read', tone: 'warn' };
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

  const setSelectOpen = open => {
    filterState.selectOpen = open;
    const wrap = element.querySelector('[data-t-select]');
    const trigger = wrap?.querySelector('[data-t-sel-trigger]');
    const list = wrap?.querySelector('[data-t-sel-list]');
    if (!trigger || !list) return;
    trigger.setAttribute('aria-expanded', String(open));
    list.hidden = !open;
  };

  const patchSelectInPlace = model => {
    const wrap = element.querySelector('[data-t-select]');
    if (!wrap) return;
    if (!model.projects.some(([name]) => name === filterState.project)) {
      filterState.project = 'All projects';
    }
    const trigger = wrap.querySelector('[data-t-sel-trigger]');
    const list = wrap.querySelector('[data-t-sel-list]');
    const sizeEl = trigger?.querySelector('.t-sel-size');
    const valEl = trigger?.querySelector('[data-t-sel-val]');
    if (valEl && valEl.textContent !== filterState.project) valEl.textContent = filterState.project;
    if (sizeEl) {
      sizeEl.replaceChildren(site.nodes(
        model.projects.map(([t, n]) => `<span><span>${C.esc(t)}</span><small>${C.esc(n)}</small></span>`).join(''),
      ));
    }
    if (list) {
      const focusedOpt = document.activeElement?.closest?.('[data-t-sel-opt]');
      const focusedVal = focusedOpt && list.contains(focusedOpt) ? focusedOpt.dataset.tSelOpt : null;
      list.replaceChildren(site.nodes(
        model.projects.map(([t, n]) =>
          `<button type="button" class="t-sel-opt" role="option" aria-selected="${t === filterState.project}" data-t-sel-opt="${C.esc(t)}"><span>${C.esc(t)}</span><small>${C.esc(n)}</small></button>`,
        ).join(''),
      ));
      if (focusedVal) {
        const match = [...list.querySelectorAll('[data-t-sel-opt]')].find(o => o.dataset.tSelOpt === focusedVal);
        match?.focus({ preventScroll: true });
      }
    }
  };

  const initDatePickerDom = () => {
    const d = element.querySelector('[data-t-date]');
    if (!d) return;
    const cal = d.querySelector('.t-date-cal');
    const today = chinaDay(Date.now());
    if (!d.dataset.value) d.dataset.month = today.slice(0, 7);
    if (cal) {
      cal.replaceChildren(site.nodes(C.dateCal(...site.calArgs(d))));
    }
    for (const native of d.querySelectorAll('.t-date-native')) native.remove();
  };

  const redrawRowsOnly = () => {
    if (!lastModel) return;
    const listSlot = element.querySelector('[data-rel-list-slot]');
    if (listSlot) replaceWithCssom(listSlot, renderReleaseList(lastModel, filterState));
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
    if (!Number.isFinite(earliest)) return;
    const delay = Math.max(0, earliest - now);
    if (delay > REFRESH_MS + 5000) return;
    expiryTimer = setTimeout(() => {
      expiryTimer = null;
      if (!element.isConnected || reader.isAuthDenied() || !reader.getState().boardPayload) return;
      reproject(Date.now());
    }, delay + 25);
  };

  const draw = (model, readerState = reader.getState()) => {
    lastModel = model;
    syncBar(model, readerState);

    if (activeVersion) {
      shellMounted = false;
      replaceWithCssom(element, renderReleaseDetailMarkup(model, activeVersion));
      globalThis.CESite.patchWorkTabsInPlace(element, 'releases', model.tabs);
      element.removeAttribute('aria-busy');
      scheduleNextExpiry(model);
      return;
    }

    if (!shellMounted) {
      replaceWithCssom(element, renderReleasesShell(model, filterState));
      globalThis.CESite.patchWorkTabsInPlace(element, 'releases', model.tabs);
      initDatePickerDom();
      if (window.location.hash === '#evidence') {
        const fold = element.querySelector('#evidence');
        if (fold) fold.open = true;
      }
      shellMounted = true;
      element.removeAttribute('aria-busy');
      scheduleNextExpiry(model);
      return;
    }

    // Patch in place so search input, combobox, date picker, and evidence fold preserve focus and state across refreshes (D48).
    globalThis.CESite.patchWorkTabsInPlace(element, 'releases', model.tabs);
    const staleSlot = element.querySelector('[data-rel-stale-slot]');
    if (staleSlot) {
      staleSlot.hidden = !model.staleNotice;
      const html = model.staleNotice
        ? `<p class="rel-notice${model.authDenied ? ' is-danger' : ''}" role="status" data-releases-stale>${C.esc(model.staleNotice)}</p>`
        : '';
      replaceWithCssom(staleSlot, html);
    }
    const trainSlot = element.querySelector('[data-rel-train-slot]');
    if (trainSlot) replaceWithCssom(trainSlot, renderTrainBody(model));

    const chartTotal = element.querySelector('[data-releases-chart-total]');
    if (chartTotal) chartTotal.textContent = renderChartHeaderTotal(model);
    const chartSlot = element.querySelector('[data-rel-chart-slot]');
    if (chartSlot) {
      const shipNumsEl = chartSlot.querySelector('details.ship-nums');
      const numbersOpen = Boolean(shipNumsEl?.open);
      const activeInChart = document.activeElement && chartSlot.contains(document.activeElement)
        ? document.activeElement
        : null;
      const savedChartFocusId = activeInChart?.getAttribute('data-focus-id') || '';
      const savedShipDay = activeInChart?.getAttribute('data-ship-day') || '';
      replaceWithCssom(chartSlot, renderChartBody(model, { numbersOpen }));
      if (savedChartFocusId) {
        const exact = [...chartSlot.querySelectorAll('[data-focus-id]')]
          .find(el => el.dataset.focusId === savedChartFocusId);
        const fallback = savedShipDay
          ? (chartSlot.querySelector('.ship-col[data-ship-day]') || chartSlot.querySelector('details.ship-nums > summary'))
          : null;
        (exact || fallback)?.focus({ preventScroll: true });
      }
    }

    patchSelectInPlace(model);

    const catSlot = element.querySelector('[data-rel-catalog-slot]');
    if (catSlot) {
      catSlot.hidden = !model.catalogNotices.length;
      const html = model.catalogNotices.length
        ? `<p class="rel-panel-notice" role="status" data-releases-catalog-notice>${C.esc(model.catalogNotices.join(' '))}</p>`
        : '';
      replaceWithCssom(catSlot, html);
    }

    const listSlot = element.querySelector('[data-rel-list-slot]');
    if (listSlot) {
      const active = document.activeElement;
      let savedFocus = null;
      if (active && listSlot.contains(active)) {
        const focusId = active.getAttribute('data-focus-id') || '';
        const links = [...listSlot.querySelectorAll('a.rel-issue-link')];
        savedFocus = { focusId, linkIndex: links.indexOf(active) };
      }
      replaceWithCssom(listSlot, renderReleaseList(model, filterState));
      if (savedFocus) {
        const exact = savedFocus.focusId
          ? [...listSlot.querySelectorAll('[data-focus-id]')].find(el => el.dataset.focusId === savedFocus.focusId)
          : null;
        const nextLinks = [...listSlot.querySelectorAll('a.rel-issue-link')];
        const fallback = savedFocus.linkIndex >= 0 && nextLinks.length
          ? nextLinks[Math.min(savedFocus.linkIndex, nextLinks.length - 1)]
          : listSlot.querySelector('[data-work-refresh]') || element.querySelector('#rel-search-q');
        const target = exact || fallback;
        if (target && !target.disabled && typeof target.focus === 'function') {
          target.focus({ preventScroll: true });
        }
      }
    }

    const evSum = element.querySelector('[data-rel-evidence-sum]');
    if (evSum) evSum.textContent = renderEvidenceSummary(model);
    const evBody = element.querySelector('[data-rel-evidence-body]');
    if (evBody) replaceWithCssom(evBody, renderEvidenceBody(model));

    element.removeAttribute('aria-busy');
    scheduleNextExpiry(model);
  };

  const reproject = (nowMs = Date.now(), state = reader.getState()) => {
    if (state.authDenied) {
      clearExpiryTimer();
      draw(buildReleasesModel(null, null, nowMs, { authDenied: true, lastGoodClock: state.lastGoodClock }), state);
      return;
    }
    if (!state.boardPayload) {
      draw(buildReleasesModel(null, null, nowMs, { readFailed: state.readFailed, lastGoodClock: state.lastGoodClock }), state);
      return;
    }
    draw(buildReleasesModel(state.boardPayload, state.answersPayload, nowMs, {
      readFailed: state.readFailed,
      answersFailed: state.answersFailed,
      answersPending: state.needsFreshAnswers,
      lastGoodClock: state.lastGoodClock,
    }), state);
  };

  const reader = createWorkReader({
    csrf,
    isConnected: () => element.isConnected,
    onChange: (state, nowMs) => reproject(nowMs, state),
    onStatusChange: state => {
      if (lastModel && !lastModel.unavailable) syncBar(lastModel, state);
    },
    onPageHide: () => {
      clearExpiryTimer();
      closeWorkInbox(page);
    },
  });

  // Delegated interactions: search input, project combobox, datechange from CESite datePickerOn.
  element.addEventListener('input', e => {
    const input = e.target.closest ? e.target.closest('#rel-search-q') : null;
    if (!input) return;
    filterState.query = input.value;
    redrawRowsOnly();
  });

  element.addEventListener('click', e => {
    const target = e.target.closest ? e.target : e.target.parentElement;
    if (!target) return;
    if (target.closest('[data-work-refresh]')) {
      reader.refresh({ forceFresh: true });
      return;
    }
    const navLink = target.closest('[data-release-nav], [data-releases-back]')
      || (activeVersion && target.closest('.sub-bar a[href="/releases"]'));
    if (navLink && element.contains(navLink) && e.button === 0 && !e.metaKey && !e.ctrlKey && !e.shiftKey && !e.altKey) {
      const href = navLink.getAttribute('href') || '';
      if (navigateInPage(href)) {
        e.preventDefault();
        return;
      }
    }
    const trigger = target.closest('[data-t-sel-trigger]');
    if (trigger && element.contains(trigger)) {
      const next = trigger.getAttribute('aria-expanded') !== 'true';
      setSelectOpen(next);
      if (next) {
        const list = element.querySelector('[data-t-sel-list]');
        const sel = list?.querySelector('[aria-selected="true"]') || list?.querySelector('[data-t-sel-opt]');
        sel?.focus({ preventScroll: true });
      }
      return;
    }
    const opt = target.closest('[data-t-sel-opt]');
    if (opt && element.contains(opt)) {
      filterState.project = opt.dataset.tSelOpt || 'All projects';
      setSelectOpen(false);
      if (lastModel) patchSelectInPlace(lastModel);
      redrawRowsOnly();
      element.querySelector('[data-t-sel-trigger]')?.focus({ preventScroll: true });
      return;
    }
    if (filterState.selectOpen && !target.closest('[data-t-select]')) {
      setSelectOpen(false);
    }
  });

  element.addEventListener('keydown', e => {
    const target = e.target.closest ? e.target : null;
    if (!target) return;
    const wrap = target.closest('[data-t-select]');
    if (!wrap) return;
    const list = wrap.querySelector('[data-t-sel-list]');
    const trigger = wrap.querySelector('[data-t-sel-trigger]');
    const opts = list ? [...list.querySelectorAll('[data-t-sel-opt]')] : [];
    if (e.key === 'Escape' && filterState.selectOpen) {
      e.preventDefault();
      setSelectOpen(false);
      trigger?.focus({ preventScroll: true });
      return;
    }
    if (target === trigger && (e.key === 'ArrowDown' || e.key === 'ArrowUp')) {
      e.preventDefault();
      setSelectOpen(true);
      const sel = list?.querySelector('[aria-selected="true"]') || opts[0];
      sel?.focus({ preventScroll: true });
      return;
    }
    if (filterState.selectOpen && target.matches('[data-t-sel-opt]') && opts.length) {
      const idx = opts.indexOf(target);
      if (e.key === 'ArrowDown') { e.preventDefault(); opts[(idx + 1) % opts.length].focus({ preventScroll: true }); }
      else if (e.key === 'ArrowUp') { e.preventDefault(); opts[(idx - 1 + opts.length) % opts.length].focus({ preventScroll: true }); }
      else if (e.key === 'Home') { e.preventDefault(); opts[0].focus({ preventScroll: true }); }
      else if (e.key === 'End') { e.preventDefault(); opts[opts.length - 1].focus({ preventScroll: true }); }
    }
  });

  element.addEventListener('datechange', e => {
    filterState.date = e.detail?.value || '';
    redrawRowsOnly();
  });

  const onPageHide = () => {
    if (!element.isConnected) return;
    reader.evictForPageHide();
  };
  const onPageShow = event => {
    if (!element.isConnected) return;
    reader.handlePageShow(event);
  };
  const onHashChange = () => {
    if (!element.isConnected) return;
    if (window.location.hash === '#evidence') {
      const fold = element.querySelector('#evidence');
      if (fold) fold.open = true;
    }
  };
  const onPopState = () => {
    if (!element.isConnected) return;
    const nextVer = releaseVersionFromLocation();
    if (nextVer !== activeVersion) {
      activeVersion = nextVer;
      shellMounted = false;
      if (lastModel) draw(lastModel, reader.getState());
    }
  };
  window.addEventListener('pagehide', onPageHide);
  window.addEventListener('pageshow', onPageShow);
  window.addEventListener('hashchange', onHashChange);
  window.addEventListener('popstate', onPopState);

  const timer = setInterval(() => {
    if (!element.isConnected) {
      clearInterval(timer);
      clearExpiryTimer();
      reader.dispose();
      window.removeEventListener('pagehide', onPageHide);
      window.removeEventListener('pageshow', onPageShow);
      window.removeEventListener('hashchange', onHashChange);
      window.removeEventListener('popstate', onPopState);
      return;
    }
    if (!document.hidden && !reader.isAuthDenied()) reader.refresh();
  }, REFRESH_MS);

  return reader.refresh();
}

if (typeof window !== 'undefined' && window.CESite && typeof window.CESite.mount === 'function') {
  window.CESite.mount('releases-page', mountReleases);
}
