// Agents (/agents) and Agent open (/agents/<id>) on the pinned v3.2.4 template (#788).
// Node set comes strictly from /api/om?view=agents (lead ruling A: no browser-side roster merging).
// Shared Workboard read, refusal rule, tabs, and top-bar chrome come from #790's om-work-read.js & om-work-pages.js.
// All HTML becomes DOM nodes solely through CESite.nodes().

import {
  PYTHON_WS_EDGES,
  REFRESH_MS,
  chinaClock,
  createWorkReader,
  guardedGetJson,
  isAbortError,
  isAuthStatus,
  renderPriorityQueue,
  stableFocusKey,
} from './om-work-read.js';

import {
  bindWorkTopBar,
  closeWorkInbox,
  countWorkingAgents,
  extractBoardWorkState,
  syncWorkTopBar,
} from './om-work-pages.js';

const CHINA_CLOCK = new Intl.DateTimeFormat('en-GB', {
  timeZone: 'Asia/Shanghai',
  hour: '2-digit',
  minute: '2-digit',
  hour12: false,
});

// Match is_agents_path and the 4096-byte HTTP request-target limit.
const AGENT_ROUTE = '/agents';
const MAX_ENCODED_SEGMENT = 4096 - (AGENT_ROUTE.length + 1);
const AGENT_ID_RE = /^[^\x00-\x1f\x7f\p{Cs}\\]{1,512}$/u;
const BAD_PERCENT_RE = /%(?![0-9A-Fa-f]{2})/;
const PROJECT_RE = /^[A-Za-z0-9_.-]{1,80}$/;
const HHMM_RE = /^\d{2}:\d{2}$/;
const STATE_SINCE_ISO_RE = /^((?!0000)[0-9]{4})-([0-9]{2})-([0-9]{2})T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9](?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])$/;
const ISSUE_RE = /#([1-9][0-9]{0,7})/;
const ROLE_DIR_NODE_RE = /^role:[^/]+\/director$/;
const DISPATCH_CTX_RE = /^([^:\s]+):(ctx_[^:\s]+)$/;
const DISPATCH_ID_RE = /^ctx_[A-Za-z0-9_-]{1,124}$/;
const COORDINATOR_RUN_RE = /^coordinator:(run_[A-Za-z0-9-]{1,96})$/;
const RUN_ID_RE = /^run_[A-Za-z0-9-]{1,96}$/;
const POD_TASK_MARKER_RE = /^\[([^\]\n]+):(a[0-9]+(?:\.[0-9]+)*)\]\s*/i;
const LEADING_ROLE_RE = /^(?:Director|Lead|Coordinator|Analyst|Designer|Builder|Implementer|Reviewer|Scout|Challenger|Tester|Worker|Release[- ]train)(?:\s*\([^)\n]{1,24}\))?\s*[·│|]\s*/i;
const ROUTE_TOKEN_RE = /^[a-z0-9][a-z0-9._-]*\/(?:low|med|medium|high|xhigh|max|minimal|ultra)(?:\s*[·│|]\s*(?:\.{3}|…)?|\s*$)/i;
const TRUNCATED_ROUTE_RE = /^[a-z0-9][a-z0-9._-]*\/[a-z]{1,6}(?:\.{3}|…)$/i;
const TRAILING_ROUTE_RE = /\s*[·│|]\s*[a-z0-9][a-z0-9._-]*\/(?:low|med|medium|high|xhigh|max|minimal|ultra)$/;
const POD_PROFILE_RE = /^(?:build-deep|build-fast|review-deep|review-fast|scout-deep|scout-fast|ui-light|ui-design|scout|builder|reviewer|designer|analyst|challenger|tester|implement|review|investigate)\s*[·│|]\s*/i;
const EFFORT_SUFFIX_RE = /^(.+?)-(low|medium|high|xhigh|max|minimal|ultra)$/i;
const CONTROL_RE = /[\u0000-\u001f\u007f]/g;
const ROUTE_SKIP_WORDS = {
  paused_agent: 'Route paused',
  soft_drained_agent: 'Route soft-drained',
  author_family: 'Same model family as the author',
  provider_refusal: 'Earlier provider refusal',
};

const VALID_PROVS = new Set(['claude', 'codex', 'antigravity', 'hermes']);
const VALID_ROLES = new Set([
  'director', 'concierge', 'lead', 'coordinator', 'analyst', 'designer',
  'scout', 'builder', 'reviewer',
]);
const ROLE_MAP = Object.freeze({
  director: 'director',
  concierge: 'concierge',
  lead: 'lead',
  coordinator: 'coordinator',
  train: 'coordinator',
  analyst: 'analyst',
  designer: 'designer',
  scout: 'scout',
  investigate: 'scout',
  helper: 'scout',
  challenger: 'scout',
  builder: 'builder',
  implementer: 'builder',
  implement: 'builder',
  fixer: 'builder',
  tester: 'builder',
  worker: 'builder',
  agent: 'builder',
  reviewer: 'reviewer',
  review: 'reviewer',
  security: 'reviewer',
});
const STATE_MAP = Object.freeze({
  working: 'working',
  finishing: 'working',
  review: 'review',
  'in-review': 'review',
  you: 'you',
  waiting: 'you',
  'needs-you': 'you',
  'waiting-on-owner': 'you',
  finished: 'finished',
  done: 'finished',
  delivered: 'finished',
  failed: 'failed',
  queued: 'queued',
  starting: 'queued',
  idle: 'idle',
  resting: 'idle',
  prompt: 'idle',
  advising: 'idle',
  parked: 'idle',
  paused: 'idle',
  sleep: 'idle',
  sleeping: 'idle',
  stopping: 'idle',
  stopped: 'idle',
  ended: 'idle',
  blocked: 'idle',
  gone: 'idle',
  silent: 'working',
  service_stopped: 'idle',
});
const EFFORT_SHORT = Object.freeze({
  medium: 'med',
  med: 'med',
  low: 'low',
  high: 'high',
  xhigh: 'xhigh',
  max: 'max',
  minimal: 'min',
  min: 'min',
  ultra: 'ultra',
});

const LIVE_PILL_STAY_MS = 2600;
const LOG_CAP = 6;
const SEEN_CAP = 500;
const VALID_LOG_KINDS = new Set([
  'dispatch', 'PASS', 'FAIL', 'question', 'escalation', 'worker_done', 'status',
  'pass', 'fail', 'review_pass', 'review_fail', 'worker_start', 'command', 'owner_reply',
  'quota_state', 'ask', 'decision_gate', 'done', 'merge_ready',
]);

// ---- Boundary validators (plain values only; carried helpers escape once) ----

const plainText = (value, maxLen = 160) => {
  if (typeof value !== 'string') return '';
  return value.replace(CONTROL_RE, '').trim().slice(0, maxLen);
};

const parseEpoch = value => {
  if (typeof value === 'number' && Number.isFinite(value) && value > 1e9) {
    return value > 1e12 ? value : value * 1000;
  }
  if (typeof value !== 'string' || !value.trim()) return NaN;
  const ms = Date.parse(value);
  return Number.isFinite(ms) ? ms : NaN;
};

const formatChinaTime = (value, fallback = '--:--') => {
  if (typeof value === 'string' && HHMM_RE.test(value.trim())) return value.trim();
  const ms = parseEpoch(value);
  if (!Number.isFinite(ms)) return fallback;
  const out = CHINA_CLOCK.format(new Date(ms));
  return HHMM_RE.test(out) ? out : fallback;
};

export function validateStateSince(value, { nowMs } = {}) {
  if (typeof value !== 'string') return '';
  const match = STATE_SINCE_ISO_RE.exec(value);
  if (!match) return '';
  const year = Number(match[1]);
  const month = Number(match[2]);
  const day = Number(match[3]);
  const cal = new Date(Date.UTC(year, month - 1, day));
  if (cal.getUTCFullYear() !== year || cal.getUTCMonth() !== month - 1 || cal.getUTCDate() !== day) return '';
  const ms = Date.parse(value);
  if (!Number.isFinite(ms) || ms <= 1e12) return '';
  if (Number.isFinite(nowMs) && ms > nowMs) return '';
  return formatChinaTime(ms, '');
}

export function cleanEmptySinceTip(text, timeWord = 'since') {
  if (typeof text !== 'string' || !text) return '';
  const word = String(timeWord || 'since');
  const marker = ` ${word} `;
  const escaped = word.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  return text
    .replace(`${marker} ·`, ' ·')
    .replace(`${marker}.`, '.')
    .replace(new RegExp(` ${escaped} $`), '');
}

export function validateAgentId(value) {
  if (typeof value !== 'string' || !AGENT_ID_RE.test(value) || value !== value.replace(PYTHON_WS_EDGES, '')
      || value === '.' || value === '..') return '';
  return encodeURIComponent(value).length <= MAX_ENCODED_SEGMENT ? value : '';
}

export function agentPathForId(id, metaMap = null) {
  const raw = metaMap?.get(id)?.rawNode || id;
  const clean = validateAgentId(raw);
  return clean ? AGENT_ROUTE + '/' + encodeURIComponent(clean) : null;
}

export function parseAgentIdFromPath(pathname) {
  const prefix = AGENT_ROUTE + '/';
  if (typeof pathname !== 'string' || !pathname.startsWith(prefix)) return null;
  const rest = pathname.slice(prefix.length);
  if (!rest || rest.includes('/') || rest.length > MAX_ENCODED_SEGMENT || BAD_PERCENT_RE.test(rest)) {
    return null;
  }
  try {
    return validateAgentId(decodeURIComponent(rest)) || null;
  } catch {
    return null;
  }
}

// Engine om-agent-map.js hardcodes 'director' as the hub id; every other node keeps its exact full board id.
export function canonicalNodeId(rawNode, role) {
  const id = validateAgentId(rawNode);
  if (!id) return '';
  if (role === 'director' && (id === 'director' || ROLE_DIR_NODE_RE.test(id))) return 'director';
  return id;
}

export function dashboardIssueHref(C, repoName, issue) {
  const proj = plainText(repoName, 80);
  const match = ISSUE_RE.exec(plainText(issue, 40));
  if (PROJECT_RE.test(proj) && match) {
    return C.url('/#row=' + encodeURIComponent(proj + '#' + match[1]));
  }
  return C.url('/');
}

const cleanDescription = value => {
  let s = plainText(value, 160);
  if (!s) return '';
  for (let i = 0; i < 4; i++) {
    const before = s;
    s = s.replace(LEADING_ROLE_RE, '').trim();
    s = s.replace(POD_TASK_MARKER_RE, '').trim();
    s = s.replace(POD_PROFILE_RE, '').trim();
    s = s.replace(ROUTE_TOKEN_RE, '').trim();
    s = s.replace(TRUNCATED_ROUTE_RE, '').trim();
    s = s.replace(TRAILING_ROUTE_RE, '').trim();
    if (s === before) break;
  }
  return /^[·│|.\u2026\s]+$/.test(s) ? '' : s;
};

export function validateRole(raw) {
  const key = plainText(raw, 40).toLowerCase();
  const mapped = Object.hasOwn(ROLE_MAP, key) ? ROLE_MAP[key] : 'builder';
  return VALID_ROLES.has(mapped) ? mapped : 'builder';
}

function configuredOwnerName() {
  const raw = String(globalThis.window?.CEUI?.deployment?.owner || '').trim();
  return raw && raw.toLowerCase() !== 'owner' ? raw : '';
}

function ownerName() {
  return configuredOwnerName() || 'owner';
}

export function validateState(raw, { lab = false } = {}) {
  const key = plainText(raw, 40).toLowerCase();
  if (!key || key === 'unknown') return { st: 'unknown', words: '' };
  if (lab && key === 'quiet') return { st: 'unknown', words: '' };
  const configured = configuredOwnerName().toLowerCase();
  if (configured ? key === `waiting-on-${configured}` : /^waiting-on-[a-z0-9][a-z0-9._-]{0,31}$/.test(key)) {
    return { st: 'you', words: '' };
  }
  if (Object.hasOwn(STATE_MAP, key)) return { st: STATE_MAP[key], words: '' };
  return { st: 'unknown', words: 'state not recognised' };
}

const validateProv = raw => {
  const key = plainText(raw, 32).toLowerCase();
  return VALID_PROVS.has(key) ? key : '';
};

export function validateEffort(raw) {
  const key = plainText(raw, 24).toLowerCase();
  return Object.hasOwn(EFFORT_SHORT, key) ? EFFORT_SHORT[key] : '';
}

const splitRoute = (model, effort, prov) => {
  const m = plainText(model, 80);
  const e = validateEffort(effort);
  const tail = !e && prov === 'antigravity' ? EFFORT_SUFFIX_RE.exec(m) : null;
  return tail ? [tail[1], validateEffort(tail[2])] : [m, e];
};

const validateIssue = raw => {
  const s = plainText(raw, 80);
  const match = ISSUE_RE.exec(s);
  return match ? match[0] : '';
};

const titleStartsWithIssue = (title, issue) => {
  if (!title || !issue) return false;
  const trimmed = title.trim();
  const check = text => text.startsWith(issue) && !/^[0-9]/.test(text.slice(issue.length));
  if (check(trimmed)) return true;
  return /^issue\s+/i.test(trimmed) && check(trimmed.replace(/^issue\s+/i, ''));
};

const isMapRow = row => {
  if (!row || typeof row !== 'object') return false;
  return true;
};

// C30 (#669) seat absence: strictly typed seat_absence on fresh Director or Lead only.
export function validateSeatAbsence(row, role, { current, stale, nowMs }) {
  if (!current || stale || (role !== 'director' && role !== 'lead')) return false;
  const status = plainText(row.status || row.st, 32).toLowerCase();
  if (status !== 'gone' && status !== 'working') return false;
  const rec = row.seat_absence;
  if (!rec || typeof rec !== 'object' || rec.absent !== true || rec.recorded_state !== 'running') {
    return false;
  }
  const from = parseEpoch(rec.observed_at);
  const until = parseEpoch(rec.fresh_until);
  return Number.isFinite(from) && Number.isFinite(until) && Number.isFinite(nowMs) && from <= nowMs && nowMs <= until;
}

const poolRoutability = (evidence, pool, prov, model) => {
  const routePool = prov === 'claude' ? 'claude-max'
    : prov === 'codex' ? 'codex'
    : prov === 'antigravity' && model
      ? (/claude|^(opus|sonnet|haiku|fable)/i.test(model) ? 'agy-claude' : 'agy-gemini')
      : '';
  if (!routePool || pool !== routePool) return undefined;
  const entry = evidence?.pools?.[pool];
  if (entry?.state !== 'held' && entry?.state !== 'routable') return undefined;
  const from = evidence.observed_at;
  const until = entry.fresh_until;
  if (!Number.isFinite(from) || !Number.isFinite(until)
      || from <= 1e9 || until <= from || until - from > 360) return undefined;
  return { state: entry.state, from: from * 1000, until: until * 1000 };
};

const isLabSeat = (row, role) =>
  (role === 'analyst' || role === 'designer') && validateAgentId(row.node || row.id).startsWith('orca-folder:');

const tabTopic = row => {
  const raw = plainText(row.tab_title, 160);
  return LEADING_ROLE_RE.test(raw) ? cleanDescription(raw) : '';
};

const rowTitle = (row, role, work) => {
  if (role === 'director') return 'Director';
  if (role === 'lead') return plainText(row.project, 80) || plainText(row.title, 80) || 'Lead';
  // A Designer's verified terminal title describes their own assignment.
  if (role === 'designer' && row.source === 'Orca terminal inventory') {
    const ownTitle = tabTopic(row);
    if (ownTitle) return ownTitle;
  }
  // R2 (a11.6): use the verified topic title when there is no more specific title.
  if (role === 'analyst' || role === 'designer') {
    const verifiedTitle = plainText(row.topic_title, 160);
    if (verifiedTitle) return verifiedTitle;
  }
  if (row.title && !row.agent_title && !row.tab_title && !row.where && !row.task) {
    return plainText(row.title, 120);
  }
  if (role === 'analyst') {
    return cleanDescription(row.topic) || tabTopic(row) || cleanDescription(row.title)
      || cleanDescription(plainText(row.where, 120).replace(/^Analyst · /, '')) || 'Analyst';
  }
  const directTitle = role === 'coordinator' ? plainText(row.direct_task_title, 120) : '';
  if (directTitle) return directTitle;
  const topic = tabTopic(row);
  const agentTitle = cleanDescription(row.agent_title) || cleanDescription(row.title);
  const issueTitle = cleanDescription(row.issue_title) || cleanDescription(work?.head) || cleanDescription(work?.item);
  const fuller = [agentTitle, issueTitle].find(t => t && !/^issue-[0-9]+/i.test(t) && t.length > topic.length);
  const preferred = topic && !(topic.endsWith('…') && fuller) ? topic : (topic ? (fuller || topic) : '');
  const primaryTitle = role === 'coordinator' ? (issueTitle || agentTitle) : (agentTitle || issueTitle);
  const descriptiveTopic = /^#?\d+(?:\s*\+\d+)?$/.test(preferred) ? '' : preferred;
  return cleanDescription(descriptiveTopic || primaryTitle || preferred || row.where || row.task) || plainText(row.node || row.id, 80);
};

const laneIndexOf = (name, C) => {
  const clean = plainText(name, 80);
  if (!clean) return undefined;
  if (C && typeof C.laneOf === 'function') return C.laneOf(clean);
  return 0;
};

function dispatchEvidence(id, ...fields) {
  const ids = [DISPATCH_CTX_RE.exec(id)?.[2], ...fields].filter(value => value != null && value !== '');
  if (ids.some(value => typeof value !== 'string' || !DISPATCH_ID_RE.test(value) || value !== ids[0])) return null;
  return ids[0] || '';
}

function exactId(...fields) {
  const ids = fields.filter(value => value != null && value !== '');
  return ids.every(value => value === ids[0] && validateAgentId(value)) ? ids[0] || '' : null;
}

// ---- Board projection and receiver identities ----

function routeSkips(value) {
  if (!Array.isArray(value) || value.length > 32) return undefined;
  const skips = [];
  for (const item of value) {
    if (!item || typeof item !== 'object' || Array.isArray(item) || Object.keys(item).length !== 3) return undefined;
    const { route, code, detail } = item;
    if (!plainText(route, 174) || route.length > 174 || !plainText(code, 64) || code.length > 64
        || !plainText(detail, 200) || detail.length > 200) return undefined;
    skips.push({ route, code, detail });
  }
  return skips;
}

export function adaptBoardToMap(payload, opts = {}) {
  const C = opts.CEUI || globalThis.window?.CEUI;
  const tab = (payload && typeof payload === 'object')
    ? (payload.tab && typeof payload.tab === 'object' ? payload.tab
      : payload.board && typeof payload.board === 'object' ? payload.board : payload)
    : {};
  const rawBuild = Array.isArray(tab.build) ? tab.build[0] : tab.build;
  const build = (rawBuild && typeof rawBuild === 'object') ? rawBuild : {};
  const stale = Boolean(tab.stale || build.stale || payload?.stale);
  const current = tab.current !== false && !stale;
  const complete = build.complete_tree === true;
  const snapshotRaw = build.snapshot_at ?? build.records_at ?? tab.snapshot_at ?? tab.now;
  const snapshotMs = parseEpoch(snapshotRaw);
  const nowMs = Number.isFinite(opts.nowMs) ? opts.nowMs
    : (Number.isFinite(snapshotMs) ? snapshotMs : Date.now());
  const snapshotAt = Number.isFinite(snapshotMs)
    ? formatChinaTime(snapshotMs, '')
    : (typeof snapshotRaw === 'string' && HHMM_RE.test(snapshotRaw.trim()) ? snapshotRaw.trim() : '');

  const workById = new Map();
  if (Array.isArray(tab.work)) {
    for (const w of tab.work) {
      if (w && typeof w === 'object' && typeof w.id === 'string') workById.set(w.id, w);
    }
  }
  const issueNames = {};
  if (tab.issue_names && typeof tab.issue_names === 'object') {
    for (const [k, v] of Object.entries(tab.issue_names)) {
      const iss = validateIssue(k);
      const nm = plainText(v, 140);
      if (iss && nm) issueNames[iss] = nm;
    }
  }

  const rawRows = (Array.isArray(tab.agents) ? tab.agents : []).filter(
    a => isMapRow(a) && Boolean(exactId(a.node, a.id)),
  );
  const dirRow = rawRows.find(a => plainText(a.role, 32).toLowerCase() === 'director');

  const byNode = new Map();
  const byRawNode = new Map();
  const nodeMeta = new Map();
  const ownerOf = new Map();
  const ambiguousNodes = new Set();

  const makeNodeFromRow = (a, role, rawNode, id) => {
    const repoName = plainText(a.project, 80);
    const rawRole = plainText(a.role, 32).toLowerCase();
    const isService = a.kind === 'service';
    const prov = validateProv(a.prov || a.agent || a.kind);
    const [model, effort] = splitRoute(a.model, a.effort, prov);
    const lab = isLabSeat(a, role);
    const absent = validateSeatAbsence(a, role, { current, stale, nowMs });
    const analystOverride = role === 'analyst' && Boolean(plainText(a.analyst_state, 32));
    const rawSt = analystOverride ? a.analyst_state : (a.st || a.status);
    const rawStLower = plainText(rawSt, 32).toLowerCase();
    const { st, words } = absent
      ? { st: 'working', words: '' }
      : (current ? validateState(rawSt, { lab: role === 'designer' || lab }) : { st: 'unknown', words: '' });
    // #853 slice 2: known states take `since` ONLY from a validated state_since transition timestamp
    // matching the current displayed state — never dispatch created_at (`since`), last output, reported_status, or snapshot clock.
    const since = st === 'unknown'
      ? formatChinaTime(a.as_of ?? snapshotRaw, snapshotAt)
      : (absent || analystOverride ? '' : validateStateSince(a.state_since, { nowMs }));
    const fullIssue = plainText(a.issue, 80);
    const shortIssue = validateIssue(fullIssue) || validateIssue(a.where);
    const work = workById.get(fullIssue) || (shortIssue && workById.get(repoName + shortIssue));
    const issueTitle = plainText(a.issue_title, 140) || plainText(work?.head, 140)
      || plainText(work?.item, 140) || (shortIssue ? issueNames[shortIssue] || '' : '');
    const title = rowTitle(a, role, work) || id;
    const pool = prov === 'antigravity' && !model ? '' : plainText(a.pool, 64);
    const handle = plainText(a.handle, 128);
    const terminal = plainText(a.terminal || a.handle, 128);
    const ln = Number.isInteger(a.ln) && a.ln >= 0 && a.ln <= 3
      ? a.ln : (role === 'lead' && repoName ? laneIndexOf(repoName, C) : undefined);

    const node = {
      id,
      role,
      title,
      prov,
      model,
      pool,
      effort,
      st,
      since,
      kids: [],
    };
    if (words) node.words = words;
    const ownerCardReason = `${ownerName()} card`;
    if (current && role === 'coordinator' && ['gate', 'review', ownerCardReason, 'owner card'].includes(a.wait_reason)) {
      node.waitReason = a.wait_reason;
      node.st = (a.wait_reason === ownerCardReason || a.wait_reason === 'owner card') ? 'you' : 'waiting';
      node.since = '';
    } else if (current && rawRole === 'concierge' && rawStLower === 'waiting') {
      node.waitReason = 'provider';
      node.st = 'waiting';
    } else if (current && complete && rawStLower === 'waiting') {
      node.st = 'waiting';
    }
    if (shortIssue && role !== 'director' && role !== 'lead'
        && !(role === 'coordinator' && titleStartsWithIssue(title, shortIssue))) {
      node.issue = shortIssue;
    }
    if (ln !== undefined) node.ln = ln;
    if (absent) node.health = 'absent';

    // X2 optional route fallback / silent output marks: drawn from data when present, absent otherwise.
    if (a.fb && typeof a.fb === 'object' && a.req && typeof a.req === 'object') {
      const reqProv = validateProv(a.req.prov || a.req.agent);
      const [reqModel, reqEffort] = splitRoute(a.req.model, a.req.effort, reqProv);
      const reqPool = plainText(a.req.pool, 64);
      const reason = plainText(a.fb.reason, 160);
      if (reqModel) {
        node.req = { prov: reqProv, model: reqModel, effort: reqEffort, pool: reqPool };
        node.fb = { reason };
      }
    } else if (current && model && a.effective_route && typeof a.effective_route === 'object'
        && a.requested_route && typeof a.requested_route === 'object') {
      const effProv = validateProv(a.effective_route.agent || a.effective_route.prov) || prov;
      const [effModel, effEffort] = splitRoute(a.effective_route.model, a.effective_route.effort, effProv);
      const reqProv = validateProv(a.requested_route.agent || a.requested_route.prov);
      const [reqModel, reqEffort] = splitRoute(a.requested_route.model, a.requested_route.effort, reqProv);
      const reqPool = plainText(a.requested_route.pool, 64);
      const fbTag = plainText(a.effective_route.fallback_tag, 64);
      const fbReason = plainText(a.effective_route.fallback_reason, 200);
      const routeDiffers = Boolean(
        reqModel && effModel && (reqProv !== effProv || reqModel !== effModel || reqEffort !== effEffort),
      );
      if (reqModel && effModel && (fbTag || fbReason || routeDiffers)) {
        node.req = { prov: reqProv, model: reqModel, effort: reqEffort, pool: reqPool };
        node.fb = { reason: fbReason || (fbTag ? fbTag.replace(/_/g, ' ') : '') };
      }
    }
    const explicitSilent = Number.isSafeInteger(a.silent) && a.silent >= 10 ? a.silent : 0;
    const outputMin = Number.isSafeInteger(a.last_output_minutes) && a.last_output_minutes >= 10
      ? a.last_output_minutes : 0;
    const boardSilent = current && !absent && rawStLower === 'silent'
      && (a.status_source === 'output-age' || outputMin >= 10)
      ? (outputMin >= 10 ? outputMin : 10)
      : 0;
    const silentMin = explicitSilent || boardSilent;
    if (silentMin >= 10 && st === 'working') {
      node.silent = silentMin;
      node.lastOut = formatChinaTime(a.lastOut || a.last_out || a.last_active, '');
    }

    const rawRun = plainText(a.run, 128);
    const run = RUN_ID_RE.test(rawRun) ? rawRun : '';
    const dispatch = dispatchEvidence(rawNode, a.dispatch_id, a.route_dispatch_id);
    const gone = rawStLower === 'gone' || absent;

    const source = plainText(a.model_source, 64);
    const rowSource = plainText(a.source, 64);
    const isResident = rowSource === 'resident roster';
    const residentUnproved = isResident && (
      st === 'unknown' || rawStLower === 'unknown' || plainText(a.state, 32).toLowerCase() === 'unknown'
    );
    const independentDispatch = dispatchEvidence(rawNode, a.route_dispatch_id);
    const rosterEnrichedOnly = !isResident && (
      dispatch === null || (Boolean(dispatch) && !independentDispatch)
    );
    const logDispatch = (dispatch === null || residentUnproved || rosterEnrichedOnly)
      ? ''
      : (isResident ? dispatch : (independentDispatch || ''));
    const routeDispatch = source === 'Pod launch record' && dispatch && a.route_dispatch_id;
    // The board uses Helper for unassigned rows and for grouping an Analyst's workers.
    const analystHelper = a.assigned_role === 'helper' && typeof a.analyst_worker_status === 'string';
    nodeMeta.set(id, {
      id,
      rawNode,
      handle,
      terminal,
      repoName,
      issue: shortIssue && role !== 'director' && role !== 'lead' ? shortIssue : '',
      issueTitle,
      role: a.role === 'helper' && (!a.assigned_role || analystHelper) ? '' : knownDispatchRole(a.role),
      isConcierge: rawRole === 'concierge',
      isService,
      run,
      dispatch,
      logDispatch,
      rowSource,
      residentUnproved,
      rosterEnrichedOnly,
      source,
      routeDispatch,
      routeSkips: routeDispatch ? routeSkips(a.route_skips) : undefined,
      poolRoutability: current ? poolRoutability(tab.pool_routability, pool, prov, model) : undefined,
      gone,
    });
    return node;
  };

  const hasAgents = rawRows.length > 0;
  const hasDirector = Boolean(dirRow);
  const director = hasDirector
    ? makeNodeFromRow(dirRow, 'director', exactId(dirRow.node, dirRow.id), 'director')
    : {
        id: 'director',
        role: 'director',
        title: 'Director',
        prov: '',
        model: '',
        pool: '',
        effort: '',
        st: 'unknown',
        since: snapshotAt,
        kids: [],
        placeholder: true,
      };

  const concierge = { kids: [] };
  const analysts = { kids: [] };
  const scouts = { kids: [] };
  const orphans = { kids: [] };
  const leads = { kids: [] };

  const remember = node => {
    byNode.set(node.id, node);
    const meta = nodeMeta.get(node.id);
    if (meta?.rawNode) byRawNode.set(meta.rawNode, node);
  };
  const put = (parent, child) => {
    parent.kids.push(child);
    ownerOf.set(child, parent);
  };
  const wouldCycle = (parent, node) => {
    if (!parent || parent === node) return true;
    for (let cur = parent; cur; cur = ownerOf.get(cur)) if (cur === node) return true;
    return false;
  };

  if (hasDirector) remember(director);

  const boardNodes = [];
  const handleCounts = new Map();
  const dispatchCounts = new Map();
  for (const row of rawRows) {
    const handle = plainText(row.handle || row.terminal, 128);
    if (handle) handleCounts.set(handle, (handleCounts.get(handle) || 0) + 1);
    const dispatch = dispatchEvidence(row.node || row.id, row.dispatch_id, row.route_dispatch_id);
    if (dispatch) dispatchCounts.set(dispatch, (dispatchCounts.get(dispatch) || 0) + 1);
  }
  for (const row of rawRows) {
    if (row === dirRow) continue;
    const rawRole = plainText(row.role, 32).toLowerCase();
    const role = validateRole(rawRole);
    const rawNode = exactId(row.node, row.id);
    const id = canonicalNodeId(rawNode, role);
    if (byNode.has(id) || id === director.id) {
      ambiguousNodes.add(id);
      continue;
    }
    const node = makeNodeFromRow(row, role, rawNode, id);
    remember(node);
    boardNodes.push([row, node]);
  }

  const leadByProject = new Map();
  for (const [, node] of boardNodes) {
    if (node.role === 'lead') {
      put(leads, node);
      const repoName = nodeMeta.get(node.id)?.repoName || node.title;
      if (repoName && !leadByProject.has(repoName)) leadByProject.set(repoName, node);
    }
  }

  // Place remaining board nodes from the board's own parent/lead/role topology.
  const remaining = [];
  for (const [row, node] of boardNodes) {
    if (node.role === 'lead') continue;
    if (node.role === 'analyst') {
      put(analysts, node);
      continue;
    }
    remaining.push([row, node]);
  }

  const isDirectorRef = raw => Boolean(
    raw && (raw === 'director' || ROLE_DIR_NODE_RE.test(raw) || (hasDirector && byRawNode.get(raw) === director)),
  );
  const isStandaloneScout = (row, node, rawRole, rawParent) => (
    node.role === 'scout'
    && (rawRole === 'scout' || rawRole === 'investigate')
    && row.unparented !== true
    && (!rawParent || isDirectorRef(rawParent))
  );
  const isDirectorLiveWorker = (row, node, rawParent) => (
    (node.role === 'reviewer' || node.role === 'builder')
    && row.unparented !== true
    && isDirectorRef(rawParent)
  );
  const hasLivePresence = (row, node) => {
    const meta = nodeMeta.get(node.id);
    const handle = meta.handle || meta.terminal;
    return (complete || current) && !ambiguousNodes.has(node.id)
      && (!handle || handleCounts.get(handle) === 1)
      && meta.dispatch !== null && (!meta.dispatch || dispatchCounts.get(meta.dispatch) === 1)
      && row.native_origin !== true && row.dispatch_owner !== 'native' && row.binding_invalid !== true
      && ![row.status, row.state, row.st].some(value => /^(?:gone|stopped|stopping|parked|finished|done|delivered|succeeded|ended|failed|absent)$/i.test(value || ''))
      && row.connected !== 'no'
      && (row.connected === 'yes' || (handle && row.source === 'resident roster' && !meta.residentUnproved));
  };
  const placeWithoutParent = (row, node) => {
    if (!hasLivePresence(row, node)) return;
    node.parentUnknown = true;
    nodeMeta.get(node.id).parentUnknown = true;
    put(complete && node.role !== 'scout' ? orphans : scouts, node);
  };

  // All nodes have been indexed, including parents appearing later in the source rows.
  for (const [row, node] of remaining) {
    const rawRole = plainText(row.role, 32).toLowerCase();
    if (node.role === 'concierge') {
      put(concierge, node);
      continue;
    }
    const rawParent = exactId(row.parent, row.parent_id);
    const parentNode = (rawParent && (byNode.get(rawParent) || byRawNode.get(rawParent))) || null;
    if (row.parent_unknown !== true && row.unparented !== true && parentNode && parentNode !== director
        && !ambiguousNodes.has(parentNode.id) && !wouldCycle(parentNode, node)) {
      put(parentNode, node);
      continue;
    }
    if (row.parent_unknown === true || row.unparented === true || rawParent === null
        || (rawParent && !isDirectorRef(rawParent))) {
      placeWithoutParent(row, node);
      continue;
    }
    const rawLead = validateAgentId(row.lead);
    const leadNode = (rawLead && (byNode.get(rawLead) || byRawNode.get(rawLead)))
      || leadByProject.get(nodeMeta.get(node.id)?.repoName || '')
      || null;
    if (leadNode && !wouldCycle(leadNode, node)) {
      put(leadNode, node);
      continue;
    }
    if (isStandaloneScout(row, node, rawRole, rawParent) || isDirectorLiveWorker(row, node, rawParent)) {
      put(complete && node.role !== 'scout' ? orphans : scouts, node);
    } else {
      placeWithoutParent(row, node);
    }
  }

  // A resolved ID can still be unreachable if its own row could not be placed.
  for (const [row, node] of remaining) {
    const parent = ownerOf.get(node);
    if (!parent || !hasLivePresence(row, node)) continue;
    let root = parent;
    while (ownerOf.has(root)) root = ownerOf.get(root);
    if ([concierge, analysts, scouts, leads, orphans].includes(root)) continue;
    parent.kids.splice(parent.kids.indexOf(node), 1);
    placeWithoutParent(row, node);
  }

  // Propagate lane index from lead to its subtree so cards inherit repository styling.
  const paintLane = (node, ln) => {
    if (node.ln === undefined && ln !== undefined) node.ln = ln;
    for (const k of node.kids) paintLane(k, node.ln);
  };
  for (const lead of leads.kids) paintLane(lead, lead.ln);

  const data = {
    director,
    concierge: concierge.kids,
    analysts: analysts.kids,
    scouts: scouts.kids,
    leads: leads.kids,
    orphans: orphans.kids,
    complete,
  };

  // Build strict R3 lookup tables over the final board-owned tree.
  const byId = new Map();
  const byCoordinatorRun = new Map();
  const byDispatch = new Map();
  const byLogDispatch = new Map();
  const seenIds = new Set();
  const seenCoordinatorRuns = new Set();
  const seenDispatches = new Set();
  const seenLogDispatches = new Set();
  const goneNodes = new Set();
  const fencedNodes = new Set();
  const inertNodes = new Set();
  if (!hasDirector) inertNodes.add(director.id);

  const indexUnique = (index, seen, key, id) => {
    if (!key) return;
    if (seen.has(key)) {
      if (index.get(key) !== id) index.delete(key);
    } else {
      seen.add(key);
      index.set(key, id);
    }
  };

  const indexFinal = node => {
    const meta = nodeMeta.get(node.id);
    indexUnique(byId, seenIds, node.id, node.id);
    indexUnique(byId, seenIds, meta.rawNode, node.id);
    if (node.role === 'lead' && meta.repoName) indexUnique(byId, seenIds, 'lead:' + meta.repoName, node.id);
    if (meta.gone) goneNodes.add(node.id);
    if (!meta.parentUnknown && !meta.isConcierge) {
      if (node.role === 'coordinator') indexUnique(byCoordinatorRun, seenCoordinatorRuns, meta.run, node.id);
      indexUnique(byDispatch, seenDispatches, meta.dispatch, node.id);
      indexUnique(byLogDispatch, seenLogDispatches, meta.logDispatch, node.id);
    }
    for (const kid of node.kids) indexFinal(kid);
  };
  if (hasDirector) indexFinal(director);
  for (const bucket of [concierge, analysts, scouts, leads, orphans]) {
    for (const node of bucket.kids) indexFinal(node);
  }

  const lookup = {
    byId,
    byCoordinatorRun,
    byDispatch,
    byLogDispatch,
    goneNodes,
    fencedNodes,
    inertNodes,
    ambiguousNodes,
    seenIds,
    meta: nodeMeta,
  };

  const parsedLog = [];
  if (current && !stale && Array.isArray(tab.log)) {
    const seenLogKeys = new Set();
    const seenLogSeqs = new Set();
    for (const entry of tab.log.slice(0, 32)) {
      if (!Array.isArray(entry) || entry.length < 5 || entry.length > 7) continue;
      const time = formatChinaTime(entry[0], '');
      if (!time) continue;
      const who = validateAgentId(entry[1]);
      const resolved = who ? resolveCommsEndpoint(who, lookup) : null;
      const resolvedMeta = resolved ? nodeMeta.get(resolved) : null;
      if (!resolved || isLogEndpointDisallowed(resolvedMeta)) continue;
      const rawKind = typeof entry[2] === 'string' ? plainText(entry[2], 32) : '';
      if (!rawKind || !VALID_LOG_KINDS.has(rawKind)) continue;
      if (entry[3] !== '↓' && entry[3] !== '↑') continue;
      if (typeof entry[4] !== 'string') continue;
      let key = '';
      if (entry.length >= 6 && entry[5] !== undefined && entry[5] !== null) {
        if (typeof entry[5] !== 'string' || !entry[5] || entry[5].length > 128
            || plainText(entry[5], 128) !== entry[5]) continue;
        key = entry[5];
      }
      let seq = null;
      if (entry.length >= 7 && entry[6] !== undefined && entry[6] !== null) {
        if (!Number.isSafeInteger(entry[6]) || entry[6] < 0) continue;
        seq = entry[6];
      }
      if (key && seenLogKeys.has(key)) continue;
      if (seq !== null && seenLogSeqs.has(seq)) continue;
      if (key) seenLogKeys.add(key);
      if (seq !== null) seenLogSeqs.add(seq);
      parsedLog.push({
        row: [time, resolved, normalizeSignalKind(rawKind), entry[3], plainText(entry[4], 240)],
        key,
        seq,
        order: parsedLog.length,
      });
    }
    if (parsedLog.some(item => item.seq !== null)) {
      parsedLog.sort((a, b) => {
        if (a.seq !== null && b.seq !== null) return b.seq - a.seq || a.order - b.order;
        if (a.seq !== null) return -1;
        if (b.seq !== null) return 1;
        return a.order - b.order;
      });
    }
  }
  const cappedLog = parsedLog.slice(0, LOG_CAP);
  const initialLog = cappedLog.map(item => item.row);
  const initialLogMeta = cappedLog.map(item => ({
    key: item.key,
    seq: item.seq,
    proof: endpointProofKey(nodeMeta.get(item.row[1])),
    fromSnapshot: true,
  }));

  const hasAgentsList = Array.isArray(tab.agents);
  const workingAgents = complete
    ? [...new Set(byId.values())].filter(id => byNode.get(id)?.st === 'working').length
    : countWorkingAgents(rawRows);

  return {
    data,
    hasAgents,
    hasAgentsList,
    workingAgents,
    hasDirector,
    snapshotAt,
    boardAt: build.board_at,
    rosterAt: build.roster_at,
    stale,
    current,
    initialLog,
    initialLogMeta,
    meta: nodeMeta,
    issueNames,
    lookup,
  };
}

// ---- Exact receiver binding ----

function knownDispatchRole(role) {
  // The roster writer uses worker when it cannot infer a role from the dispatch.
  return typeof role === 'string' && role !== 'worker' && Object.hasOwn(ROLE_MAP, role) ? ROLE_MAP[role] : '';
}

function commsIdentity(endpoint) {
  if (!endpoint || (typeof endpoint !== 'string' && typeof endpoint !== 'object')) return null;
  const isObj = typeof endpoint === 'object';
  const id = typeof endpoint === 'string' ? exactId(endpoint) : exactId(endpoint.id, endpoint.node);
  const dispatch = dispatchEvidence(id, endpoint.dispatch_id);
  const runFromId = COORDINATOR_RUN_RE.exec(id)?.[1] || '';
  const run = exactId(runFromId, endpoint.run_id, endpoint.run);
  if (id === null || dispatch === null || run === null || (run && !RUN_ID_RE.test(run))) return null;
  const aliasRole = DISPATCH_CTX_RE.exec(id)?.[1] || '';
  const suppliedRole = endpoint.role ?? '';
  if (aliasRole && suppliedRole !== '' && aliasRole !== suppliedRole) return null;
  const role = aliasRole || suppliedRole;
  if (dispatch && role !== '' && (typeof role !== 'string' || !Object.hasOwn(ROLE_MAP, role))) return null;
  const hasObservedHandle = isObj && Object.hasOwn(endpoint, 'observed_handle');
  const observedHandle = hasObservedHandle ? plainText(endpoint.observed_handle, 128) : '';
  const handle = isObj ? plainText(endpoint.handle, 128) : '';
  return { id, dispatch, runFromId, run, role: knownDispatchRole(role), handle, hasObservedHandle, observedHandle };
}

function observedTerminalHandle(raw) {
  const h = plainText(raw, 128);
  if (!h || h.startsWith('run:') || h.startsWith('dispatch:')) return '';
  const low = h.toLowerCase();
  const ownerLow = ownerName().toLowerCase();
  if (low === 'owner' || low === ownerLow || low === 'concierge' || low === 'director') return '';
  return h;
}

function bindCommsEndpoint(identity, lookup) {
  if (!identity || !lookup) return null;
  const { id, dispatch, runFromId, run, role } = identity;
  const exact = runFromId ? lookup.byCoordinatorRun.get(runFromId) : lookup.byId.get(id);
  if (id && !exact && (runFromId || lookup.seenIds.has(id) || !DISPATCH_CTX_RE.test(id))) return null;
  const fromDispatch = dispatch ? lookup.byDispatch.get(dispatch) : null;
  if (dispatch && (!fromDispatch || (exact && exact !== fromDispatch))) return null;
  const target = exact || fromDispatch;
  const meta = lookup.meta.get(target);
  if (!meta || meta.parentUnknown || meta.isConcierge || meta.dispatch === null
      || lookup.ambiguousNodes.has(target) || lookup.inertNodes.has(target)
      || (meta.dispatch && lookup.byDispatch.get(meta.dispatch) !== target)
      || (meta.dispatch && role && meta.role && meta.role !== role)
      || (run && meta.run && meta.run !== run)) return null;
  return target;
}

function isLogEndpointDisallowed(meta) {
  return !meta || meta.parentUnknown || meta.isConcierge || meta.dispatch === null
    || meta.residentUnproved || meta.rosterEnrichedOnly;
}

function resolveLogEndpoint(endpoint, lookup, opts = {}) {
  const identity = commsIdentity(endpoint);
  if (!identity || !lookup) return null;
  const { id, dispatch, runFromId, run, role, hasObservedHandle, observedHandle } = identity;
  const exact = runFromId ? lookup.byCoordinatorRun.get(runFromId) : lookup.byId.get(id);
  if (id && !exact && (runFromId || lookup.seenIds.has(id) || !DISPATCH_CTX_RE.test(id))) return null;
  const byLogDispatch = lookup.byLogDispatch || lookup.byDispatch;
  const fromDispatch = dispatch ? byLogDispatch.get(dispatch) : null;
  if (dispatch && (!fromDispatch || (exact && exact !== fromDispatch))) return null;
  const target = exact || fromDispatch;
  const meta = lookup.meta.get(target);
  if (isLogEndpointDisallowed(meta)
      || lookup.ambiguousNodes.has(target) || lookup.inertNodes.has(target) || lookup.goneNodes.has(target)
      || (meta.logDispatch && byLogDispatch.get(meta.logDispatch) !== target)
      || (meta.logDispatch && role && meta.role && meta.role !== role)
      || (run && meta.run && meta.run !== run)) return null;
  if (opts.metaRun && meta.run && meta.run !== opts.metaRun) return null;
  if (meta.logDispatch) {
    if (opts.metaDispatch && opts.metaDispatch !== meta.logDispatch) return null;
    if (!dispatch && !opts.metaDispatch) return null;
  }
  if (!hasObservedHandle) return null;
  const obs = observedTerminalHandle(observedHandle);
  const metaHandle = meta.handle || meta.terminal || '';
  if (!obs || !metaHandle || obs !== metaHandle) return null;
  return target;
}

function receiverKey(meta) {
  return meta.dispatch ? 'dispatch:' + meta.dispatch : JSON.stringify([meta.rawNode, meta.run]);
}

function endpointProofKey(meta) {
  if (!meta) return '';
  return JSON.stringify([
    meta.rawNode || '',
    meta.logDispatch || '',
    meta.run || '',
    meta.handle || meta.terminal || '',
    meta.residentUnproved ? '1' : '0',
    meta.rosterEnrichedOnly ? '1' : '0',
  ]);
}

export function fenceDepartedReceivers(adapted, roster, departed) {
  if (!adapted || !Array.isArray(roster?.agents)) return [];
  const { lookup, meta } = adapted;
  const statusByReceiver = new Map();
  for (const row of roster.agents) {
    const identity = commsIdentity(row);
    if (!identity) continue;
    const { id, dispatch } = identity;
    const target = bindCommsEndpoint(identity, lookup);
    // live_roster publishes both the role-qualified ID and the dispatch ID, even
    // when the board is missing a unique receiver for that dispatch.
    if (!target && !(dispatch && DISPATCH_CTX_RE.test(id) && row.dispatch_id === dispatch && row.id === `${row.role}:${dispatch}`
        && !lookup.seenIds.has(id) && !lookup.byDispatch.has(dispatch))) continue;
    const receiver = meta.get(target);
    const key = receiver ? receiverKey(receiver) : 'dispatch:' + dispatch;
    const witness = receiver?.dispatch ? {
      ...identity,
      dispatch: receiver.dispatch,
      role: identity.role || receiver.role,
      run: identity.run || receiver.run,
    } : identity;
    statusByReceiver.set(key, !statusByReceiver.has(key) && row.state === 'gone' ? witness : null);
  }
  for (const [key, witness] of statusByReceiver) {
    if (witness) departed.add(JSON.stringify([key, witness]));
  }
  return applyDepartedReceivers(adapted, departed);
}

function applyDepartedReceivers(adapted, departed) {
  const { lookup, meta } = adapted;
  const fenced = [];
  for (const record of departed) {
    const [key, witness] = JSON.parse(record);
    const id = bindCommsEndpoint(witness, lookup);
    if (!id || receiverKey(meta.get(id)) !== key || resolveCommsEndpoint(id, lookup) !== id) continue;
    lookup.goneNodes.add(id);
    if (lookup.fencedNodes) lookup.fencedNodes.add(id);
    fenced.push(id);
  }
  if (fenced.length && Array.isArray(adapted.initialLog) && adapted.initialLog.length) {
    const keptLog = [];
    const keptMeta = [];
    for (let i = 0; i < adapted.initialLog.length; i++) {
      const who = adapted.initialLog[i]?.[1];
      if (who && lookup.goneNodes.has(who)) continue;
      keptLog.push(adapted.initialLog[i]);
      if (Array.isArray(adapted.initialLogMeta)) keptMeta.push(adapted.initialLogMeta[i]);
    }
    adapted.initialLog = keptLog;
    if (Array.isArray(adapted.initialLogMeta)) adapted.initialLogMeta = keptMeta;
  }
  return fenced;
}

export function resolveCommsEndpoint(endpoint, lookup) {
  const id = bindCommsEndpoint(commsIdentity(endpoint), lookup);
  return id && !lookup.goneNodes.has(id) ? id : null;
}

// R2 (a7.4): preserve live_feed.classify_kind distinctions; escalation, question, and done are never merged.
export function normalizeSignalKind(raw, verdict = '') {
  const v = plainText(verdict, 24).toUpperCase();
  if (v === 'PASS') return 'PASS';
  if (v === 'FAIL' || v === 'CHANGES' || v === 'CHANGES_REQUESTED') return 'FAIL';
  const k = plainText(raw, 32);
  if (k === 'PASS' || k === 'FAIL') return k;
  const low = k.toLowerCase();
  if (low === 'pass' || low === 'review_pass') return 'PASS';
  if (low === 'fail' || low === 'review_fail') return 'FAIL';
  if (low === 'dispatch' || low === 'worker_start' || low === 'command' || low === 'owner_reply') return 'dispatch';
  if (low === 'escalation' || low === 'quota_state') return 'escalation';
  if (low === 'question' || low === 'ask' || low === 'decision_gate') return 'question';
  if (low === 'done' || low === 'worker_done' || low === 'merge_ready') return 'worker_done';
  return 'status';
}

export function adaptCommsEvent(ev, lookup, directorId = 'director') {
  if (!ev || typeof ev !== 'object') return null;
  const seq = Number.isSafeInteger(ev.seq) ? ev.seq : (Number.isFinite(Number(ev.seq)) ? Number(ev.seq) : null);
  const id = plainText(ev.id, 128);
  const replay = ev.replay === true;
  const time = formatChinaTime(ev.ts || ev.time, chinaClock(Date.now()));
  const rawKind = plainText(ev.kind || ev.type, 32).toLowerCase();
  const kind = normalizeSignalKind(ev.kind || ev.type, ev.verdict || ev.meta?.verdict);
  const isSynthLaunch = ev.source === 'orca_dispatch' && rawKind === 'dispatch' && kind === 'dispatch';
  const rawMetaRun = plainText(ev.meta?.run_id, 128);
  const metaRun = RUN_ID_RE.test(rawMetaRun) ? rawMetaRun : '';
  const rawMetaDispatch = plainText(ev.meta?.dispatch_id, 128);
  const metaDispatch = DISPATCH_ID_RE.test(rawMetaDispatch) ? rawMetaDispatch : '';
  const fromId = resolveCommsEndpoint(ev.from, lookup);
  const toId = resolveCommsEndpoint(ev.to, lookup);
  const logFromId = resolveLogEndpoint(ev.from, lookup, {
    metaRun,
    metaDispatch: ev.source !== 'orca_dispatch' ? metaDispatch : '',
  });
  const logToId = resolveLogEndpoint(ev.to, lookup, {
    metaRun,
    metaDispatch: isSynthLaunch ? metaDispatch : '',
  });
  const primaryId = kind === 'dispatch' ? logToId : logFromId;
  const dir = ev.dir === '↓' || kind === 'dispatch' || rawKind === 'command' || rawKind === 'owner_reply' ? '↓' : '↑';
  const fromDirector = fromId === directorId || plainText(ev.from?.role, 32).toLowerCase() === 'director';
  const starPrefix = fromDirector && (kind === 'dispatch' || rawKind === 'command') ? '★ ' : '';
  const text = plainText(ev.text, 64) || (starPrefix + kind + ' ' + dir);
  const msg = plainText(ev.msg || ev.summary || ev.subject, 240);
  const primaryEp = kind === 'dispatch' ? (ev.to || ev.from) : (ev.from || ev.to);
  const fallbackEp = kind === 'dispatch' ? ev.from : ev.to;
  const rawFromId = typeof ev.from === 'string' ? validateAgentId(ev.from) : validateAgentId(ev.from?.id || ev.from?.node);
  const rawToId = typeof ev.to === 'string' ? validateAgentId(ev.to) : validateAgentId(ev.to?.id || ev.to?.node);
  const logWho = validateAgentId(ev.logWho)
    || (kind === 'dispatch' ? (toId || rawToId || fromId || rawFromId || '') : (fromId || rawFromId || toId || rawToId || ''));
  const epObj = (primaryEp && typeof primaryEp === 'object') ? primaryEp
    : ((fallbackEp && typeof fallbackEp === 'object') ? fallbackEp : null);
  const logLabel = cleanDescription(epObj?.label || epObj?.title) || plainText(epObj?.label || epObj?.title, 120) || logWho;
  const logRole = epObj?.role ? validateRole(epObj.role) : 'builder';
  return {
    id, seq, replay, time, fromId, toId, primaryId, logWho, logLabel, logRole, kind, dir, text, msg,
  };
}

export function resolveSelectionId(rawId, model, lookup) {
  const id = validateAgentId(rawId);
  if (!id || !model?.byId) return null;
  if (model.byId.has(id) && !lookup?.inertNodes?.has(id)) return id;
  const resolved = lookup?.byId?.get(id);
  return typeof resolved === 'string' && model.byId.has(resolved) && !lookup?.inertNodes?.has(resolved)
    ? resolved : null;
}

// ---- View helpers (markup strings consumed strictly through CESite.nodes) ----

const amRcls = (n, A) => 'r-' + (A.AM_RCLS[n.role] || 'worker');
const amGlyph = (n, A) => (A.AM_ROLES[n.role] || ['', '▪'])[1];
const stToneOf = st => st === 'you' ? 'warn' : st === 'failed' ? 'danger'
  : st === 'finished' ? 'ok' : st === 'working' ? 'working' : st === 'review' ? 'review'
  : st === 'unknown' ? 'unknown' : 'neutral';

export function buildLogRowMarkup(C, A, M, row, isNew = false) {
  const [time, whoId, kind, dir, msg, fallbackLabel = '', fallbackRole = 'builder'] = row;
  const n = (M?.byId && M.byId.get(whoId)) || { title: fallbackLabel || whoId || 'agent', role: fallbackRole };
  const safeKind = ['dispatch', 'PASS', 'FAIL', 'question', 'escalation', 'worker_done', 'status'].includes(kind) ? kind : 'status';
  return `<div class="am-log-row${isNew ? ' is-new' : ''}">`
    + `<span class="lt">${C.esc(time || '--:--')}</span>`
    + `<b>${C.rm(amGlyph(n, A))} ${C.esc(n.title)}</b>`
    + `<span class="lk k-${C.esc(safeKind)}">${C.esc(safeKind)} ${C.esc(dir === '↓' ? '↓' : '↑')}</span>`
    + `<span class="lm">${C.iss(msg || '')}</span>`
    + `</div>`;
}

export function buildLogMarkup(C, A, M, rows) {
  const list = Array.isArray(rows) ? rows.slice(0, LOG_CAP) : [];
  const body = list.length
    ? list.map(r => buildLogRowMarkup(C, A, M, r, false)).join('')
    : '<div class="empty inline"><span class="eg">·</span><b>No signals yet</b><span>Dispatches and status mail appear here as they happen.</span></div>';
  return '<section class="am-session-log" aria-label="Session log" data-am-log>'
    + '<div class="panel-hd"><span class="hd-l">Session log</span>'
    + '<span class="hd-r"><i class="live-dot" aria-hidden="true"></i> from Orca comms</span></div>'
    + body + '</section>';
}

// v3.2.8 D97 item 5: the legend counts the models the map's seats run; a model button highlights its seats.
const AM_MODEL_NAMES = {
  'opus-5-5': ['Opus', 'opus', 'claude-opus', 'claude-opus-5-5', 'opus-5-6', 'claude-opus-5-6'],
  'sonnet-5-5': ['Sonnet', 'sonnet', 'claude-sonnet-5-5', 'sonnet-5-6', 'claude-sonnet-5-6'],
  'haiku-5-5': ['Haiku', 'haiku', 'claude-haiku-5-5'],
  'fable-5-2': ['Fable', 'fable', 'claude-fable-5-2'],
  'gpt-6.2-sol': ['Codex', 'sol', 'gpt-6.1-sol'],
  'gpt-6.1-terra': ['Terra', 'terra'],
  'gpt-6.3-astra': ['Astra', 'astra', 'gpt-6.2-astra'],
  'gpt-6-luna': ['Luna', 'luna'],
  'gemini-4-neon': ['Neon', 'neon'],
  'gemini-helium': ['Helium', 'helium'],
  'gemini-4-hydrogen': ['Hydrogen', 'hydrogen'],
};
const AM_MODEL_PROV = {
  'opus-5-5': 'claude',
  'sonnet-5-5': 'claude',
  'haiku-5-5': 'claude',
  'fable-5-2': 'claude',
  'gpt-6.2-sol': 'codex',
  'gpt-6.1-terra': 'codex',
  'gpt-6.3-astra': 'codex',
  'gpt-6-luna': 'codex',
  'gemini-4-neon': 'antigravity',
  'gemini-helium': 'antigravity',
  'gemini-4-hydrogen': 'antigravity',
};
const AM_MODEL_UNRECORDED = 'not-recorded';
const AM_MODEL_KEYS = new Map(Object.entries(AM_MODEL_NAMES).flatMap(([key, [, ...aliases]]) =>
  [key, ...aliases].map(alias => [alias, key]),
));
const legendModelKey = model => AM_MODEL_KEYS.get(model?.toLowerCase()) || model;
const legendModelProv = (model, fallbackProv = '') => {
  if (!model || model === AM_MODEL_UNRECORDED) return '';
  if (Object.hasOwn(AM_MODEL_PROV, model)) return AM_MODEL_PROV[model];
  const low = model.toLowerCase();
  if (/^(?:claude[-_])?(?:opus|sonnet|haiku|fable)\b/.test(low)) return 'claude';
  if (/^(?:gpt[-_]|codex|sol|terra|astra|luna)\b/.test(low)) return 'codex';
  if (/^(?:gemini[-_]|neon|helium|hydrogen)\b/.test(low)) return 'antigravity';
  return fallbackProv === 'claude' || fallbackProv === 'codex' || fallbackProv === 'antigravity' ? fallbackProv : '';
};
export function legendModelCounts(M) {
  const counts = new Map();
  if (!M?.byId) return [];
  for (const n of M.byId.values()) {
    if (n.more) continue;
    if (!n.model) {
      const entry = counts.get(AM_MODEL_UNRECORDED) || {
        model: AM_MODEL_UNRECORDED, prov: '', label: 'not recorded', count: 0, unrecorded: true,
      };
      entry.count++;
      counts.set(AM_MODEL_UNRECORDED, entry);
      continue;
    }
    const model = legendModelKey(n.model);
    const prov = legendModelProv(model, n.prov);
    const entry = counts.get(model) || { model, prov, label: AM_MODEL_NAMES[model]?.[0] || model, count: 0 };
    if (!entry.prov && prov) entry.prov = prov;
    entry.count++;
    counts.set(model, entry);
  }
  return [...counts.values()].sort((a, b) =>
    (a.unrecorded ? 1 : 0) - (b.unrecorded ? 1 : 0) || b.count - a.count || a.label.localeCompare(b.label));
}

export function buildLegendModelsMarkup(C, models, active = null) {
  if (!models.length) return '';
  return `<dt data-am-models-dt>Models</dt><dd class="am-leg-models" data-am-models>${models.map(m =>
    `<button type="button" class="am-mod-btn" data-am-model="${C.esc(m.model)}"${m.prov ? ` data-identity="${C.esc(m.prov)}"` : ''} aria-pressed="${m.model === active}">`
    + `${m.unrecorded ? C.sg('unknown') : C.provIc(m.prov)}<span>${C.esc(m.label)}</span> <b>${C.esc(String(m.count))}</b></button>`).join('')}</dd>`;
}

// Legend omits parked CLI-older item (#669), keeps X2 Route and output row; signal swatch colours live in om-agents.css.
export function buildLegendMarkup(C, A, M = null) {
  const role = (cls, g, name) => `<span class="kr ${cls}"><span class="g" aria-hidden="true">${C.rm(g)}</span>${C.esc(name)}</span>`;
  const lane = (i, name) => `<span class="kr ln${i}"><span class="swl"></span><span class="sw2"></span>${C.esc(name)}</span>`;
  const absentHealth = A.AM_HEALTH.absent;
  return `<details class="disc am-legend" open data-identity="agent-map">`
    + `<summary><span>Legend</span><span class="sum-r">models · roles · repositories · states · signals</span></summary>`
    + `<dl class="am-legend-body">`
    + buildLegendModelsMarkup(C, legendModelCounts(M))
    + `<dt>Roles</dt><dd>`
    + role('r-director', '★', 'Director')
    + role('r-concierge', '◈', 'OM Hermes')
    + role('r-lead', '◆', 'Lead')
    + role('r-coord', '◎', 'Coordinator')
    + role('r-analyst', '△', 'Analyst')
    + role('r-designer', '✎', 'Designer')
    + role('r-worker', '⚒', 'Builder')
    + role('r-worker', '✓', 'Reviewer')
    + role('r-scout', '⌕', 'Scout')
    + `</dd>`
    + `<dt>Repositories</dt><dd>${Object.entries(C.LANES).map(([n, i]) => lane(i, n)).join('')}</dd>`
    + `<dt>States</dt><dd>`
    + `<span class="kr">${C.sg('working')}working</span>`
    + `<span class="kr">${C.sg('review')}in review</span>`
    + `<span class="kr">${C.sg('ok')}finished</span>`
    + `<span class="kr">${C.sg('danger')}failed</span>`
    + `<span class="kr">${C.sg('warn')}waiting on ${C.esc(ownerName())}</span>`
    + (M?.data.complete ? `<span class="kr">${C.sg('queued')}waiting</span>` : '')
    + `<span class="kr">${C.sg('neutral')}idle</span>`
    + `<span class="kr">${C.sg('queued').replace('t-queued', 't-neutral')}queued</span>`
    + `<span class="kr">${C.sg('unknown')}state not reported</span>`
    + `</dd>`
    + `<dt>Seat health</dt><dd>`
    + `<span class="kr t-warn">${C.sgPlain(absentHealth[0])}${C.esc(absentHealth[1])}</span>`
    + `<span class="kr t-m">on a Director or Lead only, beside its state</span>`
    + `</dd>`
    + `<dt>Route and output</dt><dd>`
    + `<span class="kr t-info">${C.sgPlain('fallback')}fallback route</span>`
    + `<span class="kr t-warn">${C.sgPlain('silent')}silent ${C.esc(String(A.AM_SILENT_MIN))} minutes or more</span>`
    + `</dd>`
    + `<dt>Signals</dt><dd>`
    + `<span class="kr k-dispatch"><span class="pk solid"></span>dispatch ↓</span>`
    + `<span class="kr"><span class="pk"></span>status ↑ · mail</span>`
    + `<span class="kr k-PASS"><span class="pk"></span>PASS ↑</span>`
    + `<span class="kr k-FAIL"><span class="pk"></span>FAIL ↑</span>`
    + `<span class="kr k-question"><span class="pk"></span>question ↑</span>`
    + `<span class="kr t-m">one packet per Orca event, along the real route</span>`
    + `</dd>`
    + `</dl></details>`;
}

export function buildDrawerMarkup(C, A, M, id, {
  metaMap, issueNames, logRows, snapshotAt, sheet = false, nowMs = Date.now(), stale = false,
}) {
  const n = M.byId.get(id);
  if (!n) return '';
  const meta = metaMap?.get(id) || {};
  const chain = [...A.amAncestors(M, id)].reverse().map(p => M.byId.get(p)).filter(Boolean);
  const repoName = meta.repoName || (n.ln != null ? Object.keys(C.LANES).find(k => C.LANES[k] === n.ln) : '') || '';
  const kids = (M.kidsOf.get(id) || []).map(k => M.byId.get(k)).filter(Boolean);
  const nodeIssue = n.issue || meta.issue || '';
  const rawIssueDetail = meta.issueTitle || issueNames?.[nodeIssue] || n.title;
  const cleanIssueDetail = nodeIssue && rawIssueDetail
    ? rawIssueDetail.replace(new RegExp(`^(?:issue\\s+)?${nodeIssue.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}(?![0-9])\\s*(?:[·:|—–-]\\s*)?`, 'i'), '').trim()
    : rawIssueDetail;
  const issueLabel = nodeIssue ? (cleanIssueDetail ? `${nodeIssue} (${cleanIssueDetail})` : nodeIssue) : '';
  const issueHref = dashboardIssueHref(C, repoName, nodeIssue);
  const last = (logRows || []).find(r => r[1] === id || (meta.rawNode && r[1] === meta.rawNode)) || null;
  const roleLabel = meta.isConcierge ? 'OM Hermes' : meta.isService ? 'Service'
    : (A.AM_ROLES[n.role] || ['Worker'])[0];
  const stateLabel = A.amWord(n);
  const timeWord = A.amTimeWord(n);
  const health = n.health === 'absent' ? A.AM_HEALTH.absent : null;
  const terminal = meta.terminal || meta.handle || '—';
  const routeLine = n.model
    ? `${n.model}${n.effort ? ' · ' + n.effort : ''}`
    : 'not recorded';
  const configuredTag = n.model && meta.source === 'configured'
    ? '<span class="t-m" data-route-source="configured">configured</span>'
    : '';
  const focusPrefix = stableFocusKey('am-drw', id);
  const closeBtn = `<button type="button" class="btn ghost ibtn sm" data-am-close data-focus-id="${C.esc(focusPrefix)}:close" aria-label="Close agent detail">${C.ic('close', 'ic-xs')}</button>`;
  const crumbs = (meta.parentUnknown || meta.isConcierge) ? 'not recorded' : chain.map(p =>
    `<span class="kr ${amRcls(p, A)}${p.ln != null ? ` lane ln${p.ln}` : ''}"><span class="g" aria-hidden="true">${C.rm(amGlyph(p, A))}</span>${C.esc(p.title)}</span><span>→</span>`,
  ).join('') + `<b class="t-h">${C.esc(n.title)}</b>`;

  const verifiedKids = kids.filter(k => !metaMap?.get(k.id)?.parentUnknown && !metaMap?.get(k.id)?.isConcierge);
  const directsRow = verifiedKids.length
    ? `<div class="am-directs t-m"><span>Directs ${C.esc(String(verifiedKids.length))}:</span>${verifiedKids.map(k =>
        `<span class="am-direct-item">${C.rm(amGlyph(k, A))}<span>${C.esc(k.title)}</span></span>`,
      ).join('<span aria-hidden="true">·</span>')}</div>`
    : '';

  const healthRow = health
    ? `<dt>Seat health</dt><dd class="hb-dd">${A.amHealth({ health: n.health })
      .replace(` data-tip="${C.esc(health[1])}"`, '')
      .replace(`<span>${health[2]}</span>`, `<span>${C.esc(health[1])}</span>`)}<span class="t-m">${C.esc(health[3])}</span></dd>`
    : '';

  const fbBlock = n.fb && n.req
    ? `<span class="rk t-info" data-route-mark="fallback">${C.sgPlain('fallback', 'is-ch')}<span>fallback route</span></span>`
      + `<span class="fb-ask" data-route-asked><span>asked for</span><span class="prov-title" data-identity="${C.esc(n.req.prov || '')}">${C.provIc(n.req.prov || '')}<span>${C.esc(n.req.model)}${n.req.effort ? ' · ' + C.esc(n.req.effort) : ''}</span></span></span>`
      + (n.fb.reason ? `<span class="t-m" data-route-reason>${C.esc(n.fb.reason)}</span>` : '')
    : '';

  let routeSkipsRow = '';
  if (meta.routeDispatch) {
    const skips = meta.routeSkips;
    const lines = skips === undefined ? 'Not recorded' : skips.length === 0 ? 'None'
      : skips.map(({ route, code, detail }) => {
        const words = Object.hasOwn(ROUTE_SKIP_WORDS, code) ? ROUTE_SKIP_WORDS[code] : detail;
        return `<div>${C.esc(route)} · ${C.esc(words)}</div>`;
      }).join('');
    routeSkipsRow = `<dt>Routes skipped</dt><dd data-route-skips>${lines}</dd>`;
  }

  const silentRow = n.st === 'working' && n.silent
    ? `<dt>Output</dt><dd class="hb-dd"><span class="rk t-warn" data-route-mark="silent">${C.sgPlain('silent', 'is-ch')}<span>silent ${C.esc(String(n.silent))}m</span></span><span class="t-m">Orca says working, but the terminal has printed nothing since ${C.esc(n.lastOut || '--:--')}. ${C.esc(String(A.AM_SILENT_MIN))} minutes is the limit.</span></dd>`
    : '';

  const poolFact = meta.poolRoutability;
  const poolMark = !stale && poolFact && poolFact.from <= nowMs && nowMs < poolFact.until
    ? C.st(poolFact.state === 'held' ? 'warn' : 'ok', poolFact.state)
    : '<span class="t-m">routability unavailable</span>';
  const poolRow = n.pool
    ? `<dt>Pool</dt><dd><code>${C.esc(n.pool)}</code> ${poolMark}${n.fb && n.req?.pool ? ` <span class="t-m">· asked for <code>${C.esc(n.req.pool)}</code></span>` : ''}</dd>`
    : '';

  const repoRow = repoName ? `<dt>Repository</dt><dd>${C.repo(repoName)}</dd>` : '';
  const issueRow = issueLabel ? `<dt>Issue</dt><dd>${C.iss(issueLabel)}</dd>` : '';
  const lastRow = last
    ? `<div class="oh-out">${C.esc(last[0])} · ${C.esc(last[4] || '')}</div>`
    : '<span class="t-m">No mail from this agent in this session.</span>';
  const workLink = issueLabel
    ? `<a href="${issueHref}" class="btn pri" data-focus-id="${C.esc(focusPrefix)}:open-issue"><span>Open ${C.esc(issueLabel)} in Work</span></a>`
    : '';

  return `<aside class="drw${sheet ? ' sheet am-sheet' : ''}" data-identity="agent-map" data-am-drawer data-agent-id="${C.esc(id)}" data-focus-id="${C.esc(focusPrefix)}:panel" tabindex="-1" aria-label="Agent detail">`
    + `<div class="drw-hd"><div><h3><span class="kr ${amRcls(n, A)}${n.ln != null ? ` lane ln${n.ln}` : ''}">${meta.isConcierge ? '' : `<span class="g" aria-hidden="true">${C.rm(amGlyph(n, A))}</span>`}${C.esc(n.title)}</span></h3>`
    + `<div class="sub"><span>${C.esc(roleLabel)}</span>${C.st(stToneOf(n.st), stateLabel)}${n.since ? `<span>${C.esc(timeWord)} ${C.esc(n.since)}</span>` : ''}</div></div>${closeBtn}</div>`
    + `<div class="drw-body">`
    + `<div class="drw-sec"><span class="eyebrow">Reports to</span><div class="am-crumbs">${crumbs}</div>${directsRow}</div>`
    + `<div class="drw-sec"><span class="eyebrow">Snapshot${snapshotAt ? ' · ' + C.esc(snapshotAt) : ''}</span><dl class="kv-grid">`
    + healthRow
    + `<dt>Route</dt><dd class="hb-dd${n.fb ? ' fb-dd' : ''}"><span class="prov-title" data-identity="${C.esc(n.prov || '')}" data-route="drawer">${C.provIc(n.prov || '')}<span>${C.esc(routeLine)}</span></span>${configuredTag}${fbBlock}</dd>`
    + routeSkipsRow
    + silentRow
    + poolRow
    + repoRow
    + issueRow
    + `<dt>Terminal</dt><dd><code>${C.esc(terminal)}</code></dd>`
    + `</dl></div>`
    + `<div class="drw-sec"><span class="eyebrow">Last message · Orca comms</span>${lastRow}`
    + `<span class="kit-note">The snapshot carries fields and mail only. Live terminal output is not part of it.</span></div>`
    + workLink
    + '</div></aside>';
}

// ---- Focus capture & restore across drawer/map redraws (R4 / a11.5) ----

function captureFocus(hostEl) {
  const active = document.activeElement;
  if (!active || active === document.body || !hostEl.contains(active)) return null;
  const focusId = active.getAttribute?.('data-focus-id');
  if (focusId) return { kind: 'focus-id', id: focusId };
  const card = active.closest?.('.am3-n[data-id]');
  if (card && hostEl.contains(card)) return { kind: 'node', id: card.dataset.id };
  return null;
}

function restoreFocus(hostEl, saved) {
  if (!saved) return;
  const active = document.activeElement;
  if (active && active !== document.body && hostEl.contains(active)) {
    if (saved.kind === 'focus-id' && active.getAttribute?.('data-focus-id') === saved.id) return;
    if (saved.kind === 'node' && active.dataset?.id === saved.id) return;
  }
  if (saved.kind === 'focus-id') {
    const target = [...hostEl.querySelectorAll('[data-focus-id]')].find(el => el.dataset.focusId === saved.id);
    if (target && !target.disabled && typeof target.focus === 'function') {
      target.focus({ preventScroll: true });
    }
    return;
  }
  if (saved.kind === 'node') {
    const target = [...hostEl.querySelectorAll('.am3-n[data-id]')].find(el => el.dataset.id === saved.id);
    if (target && typeof target.focus === 'function') target.focus({ preventScroll: true });
  }
}

// ---- Live page controller ----

export function mountAgents(hostEl) {
  const C = window.CEUI;
  const A = window.CEAM;
  const S = window.CESite;
  if (!C || !A || !S || !hostEl) return Promise.resolve();

  const page = hostEl.closest('.page');
  const root = hostEl.closest('[data-page-root]') || document.documentElement;
  const csrf = (document.querySelector('meta[name="om-csrf"]') || {}).content || '';

  let disposed = false;
  let map = null;
  let adapted = null;
  let lastWorkState = null;
  let lastRenderSig = '';
  let lastLayoutGeo = '';
  let selectedId = null;
  let logRows = [];
  let logMeta = [];
  let es = null;
  let hadStreamDisconnect = false;
  let refreshTimer = null;
  let agentsController = null;
  let agentsGen = 0;
  let agentsRefreshFailed = false;
  let agentsAuthDenied = false;
  let pageHidden = false;
  let awaitingRestore = false;
  let awaitingBoardRestore = false;
  let inView = true;
  let io = null;
  let ro = null;
  let relayoutRaf = null;

  const makeSeenTracker = () => {
    const ids = new Set();
    const queue = [];
    return {
      has(key, seqKey) {
        return Boolean((key && ids.has(key)) || (seqKey && ids.has(seqKey)));
      },
      remember(key, seqKey) {
        for (const k of [key, seqKey]) {
          if (!k || ids.has(k)) continue;
          ids.add(k);
          queue.push(k);
          while (queue.length > SEEN_CAP) ids.delete(queue.shift());
        }
      },
      clear() {
        ids.clear();
        queue.length = 0;
      },
      get size() { return ids.size; },
    };
  };

  const departedReceivers = new Set();
  const flights = new Map();
  const seenRowIds = makeSeenTracker();
  const seenSignalIds = makeSeenTracker();
  const reducedMotion = typeof window.matchMedia === 'function'
    ? window.matchMedia('(prefers-reduced-motion: reduce)')
    : { matches: false, addEventListener() {}, removeEventListener() {} };

  const isConnected = () => !disposed && hostEl.isConnected;
  const isTouchNow = () => root.hasAttribute('data-touch')
    || (typeof window.matchMedia === 'function' && window.matchMedia('(pointer: coarse)').matches);
  const isSideDrawer = () => (root.offsetWidth || window.innerWidth || 1440) >= 900;

  const syncPlayState = () => {
    if (disposed) return;
    const playing = inView && !document.hidden && !reducedMotion.matches;
    document.documentElement.dataset.amPlay = playing ? 'on' : 'off';
    const amEl = hostEl.querySelector('.am3');
    if (amEl) amEl.classList.toggle('in-view', inView && !document.hidden);
  };

  const isSingleLineBar = bar => {
    const sum = bar.querySelector('.am3-sum');
    const tools = bar.querySelector('.am3-tools');
    if (!sum || !tools) return false;
    const sumRect = sum.getBoundingClientRect();
    const toolsRect = tools.getBoundingClientRect();
    if (!sumRect.width || !toolsRect.width) return false;
    if (toolsRect.top >= sumRect.bottom - 1 || sumRect.top >= toolsRect.bottom - 1) return false;
    const lay = tools.querySelector('[data-am-lay]');
    const seg = tools.querySelector('.seg');
    if (lay && seg) {
      const layRect = lay.getBoundingClientRect();
      const segRect = seg.getBoundingClientRect();
      if (layRect.width > 0 && segRect.width > 0
          && (segRect.top >= layRect.bottom - 1 || layRect.top >= segRect.bottom - 1)) {
        return false;
      }
    }
    return true;
  };

  const syncDetailBarCompact = root => {
    const bar = root?.querySelector('.am3-bar');
    if (!bar) return false;
    const prev = bar.dataset.amDetailCompact === '1';
    delete bar.dataset.amDetailCompact;
    const normalH = bar.offsetHeight;
    if (!normalH) return false;
    bar.dataset.amDetailCompact = '1';
    const compactH = bar.offsetHeight;
    const compact = compactH < normalH && isSingleLineBar(bar);
    if (!compact) delete bar.dataset.amDetailCompact;
    return compact !== prev;
  };

  const decorateDetailControls = root => {
    const doc = root?.ownerDocument || document;
    for (const btn of root?.querySelectorAll('[data-am-detail]') || []) {
      if (btn.querySelector('.ck')) continue;
      const label = (btn.textContent || '').trim();
      const ck = doc.createElement('i');
      ck.className = 'ck';
      ck.setAttribute('aria-hidden', 'true');
      ck.textContent = '✓';
      const span = doc.createElement('span');
      span.textContent = label;
      btn.replaceChildren(ck, span);
    }
  };

  const syncLiveCardHrefs = targetMap => {
    if (!targetMap?.els) return;
    for (const [id, el] of targetMap.els) {
      if (id.startsWith('more:')) continue;
      const href = agentPathForId(id, adapted?.meta);
      if (!href || adapted?.lookup.inertNodes.has(id)) {
        el.removeAttribute('href');
        el.setAttribute('aria-disabled', 'true');
        el.tabIndex = -1;
        el.dataset.inert = '1';
        continue;
      }
      if (el.dataset.inert) {
        delete el.dataset.inert;
        el.removeAttribute('aria-disabled');
        el.removeAttribute('tabindex');
      }
      if (el.getAttribute('href') !== href) el.setAttribute('href', href);
      const meta = adapted?.meta?.get(id);
      const node = targetMap.M?.byId?.get(id);
      if (meta?.parentUnknown || meta?.isConcierge) {
        const correctTip = tip => tip.replace(/ · reports to .*?(?=\. \d+ agents folded, activate to unfold$|$)/i,
          meta.parentUnknown ? ' · parent unknown' : '');
        if (el.dataset.tip) el.dataset.tip = correctTip(el.dataset.tip);
        const aria = el.getAttribute('aria-label');
        if (aria) el.setAttribute('aria-label', correctTip(aria));
      }
      if (node && !node.since) {
        const timeWord = A.amTimeWord(node);
        if (el.dataset.tip) el.dataset.tip = cleanEmptySinceTip(el.dataset.tip, timeWord);
        const aria = el.getAttribute('aria-label');
        if (aria) el.setAttribute('aria-label', cleanEmptySinceTip(aria, timeWord));
      }
      const rt = el.querySelector('.r3 .rt');
      if (rt) {
        if (node && !node.model && !node.effort && rt.textContent.trim() === '·') {
          rt.textContent = 'not recorded';
        }
      }
      const r3 = el.querySelector('.r3');
      if (r3) {
        const existingCfg = r3.querySelector('[data-route-source="configured"]');
        if (node?.model && meta?.source === 'configured') {
          if (!existingCfg) {
            const badge = document.createElement('span');
            badge.className = 't-m';
            badge.dataset.routeSource = 'configured';
            badge.textContent = 'configured';
            r3.appendChild(badge);
          }
        } else if (existingCfg) {
          existingCfg.remove();
        }
      }
    }
    // The kit highlights exact IDs; add visible representatives of aliases in the selected legend group.
    const modelFilter = targetMap.modelFilter;
    if (!targetMap.sel && modelFilter) {
      const full = targetMap.full || A.amModel(targetMap.data);
      const aliased = new Set();
      for (const node of full.byId.values()) {
        if (node.more) continue;
        const key = node.model ? legendModelKey(node.model) : AM_MODEL_UNRECORDED;
        if (node.model !== modelFilter && key === modelFilter) {
          aliased.add(targetMap.vis(node.id));
        }
      }
      for (const id of aliased) targetMap.els.get(id)?.classList.add('is-rel');
      for (const path of targetMap.svg.querySelectorAll('path[data-from][data-to]')) {
        const { from, to } = path.dataset;
        if (aliased.has(from) || aliased.has(to)) {
          path.classList.toggle('hi', Boolean(targetMap.els.get(from)?.classList.contains('is-rel')
            && targetMap.els.get(to)?.classList.contains('is-rel')));
        }
      }
    }
  };

  const computeGeometry = () => {
    const W = root.offsetWidth || window.innerWidth || 1440;
    const H = window.innerHeight || 900;
    const touch = isTouchNow();
    const top = 48 + 40;
    const chrome = top + 44;
    const hb = Math.max(260, H - chrome - (W < 700 ? 8 : 20));
    return { W, H, touch, top, hb };
  };

  const pushAgentUrl = id => {
    if (disposed) return;
    const want = id ? agentPathForId(id, adapted?.meta) : AGENT_ROUTE;
    if (want && window.location.pathname !== want) {
      window.history.pushState({ agentId: id || null }, '', want);
    }
  };

  const cancelFlights = (id = null) => {
    for (const [animation, flight] of flights) {
      if (!id || id === flight.to) animation.cancel();
    }
  };

  const teardownStream = () => {
    es?.close();
    es = null;
    hadStreamDisconnect = false;
    cancelFlights();
  };

  const canRead = () => isConnected() && !pageHidden && !agentsAuthDenied;
  const canStream = () => canRead() && !awaitingRestore && adapted?.current && adapted.hasAgents;
  const receiverDrawn = id => Boolean(id && map?.els.has(id) && map.vis(id) === id);
  const canLand = id => canStream() && receiverDrawn(id) && resolveCommsEndpoint(id, adapted.lookup) === id;

  const syncChrome = () => {
    if (!isConnected()) return;
    const denied = agentsAuthDenied;
    const ws = awaitingRestore ? null : lastWorkState;
    const liveWorking = !denied && !awaitingRestore && !agentsRefreshFailed
      && adapted?.current && !adapted.stale && adapted.hasAgentsList
      ? adapted.workingAgents
      : null;
    const useTreeCounts = !adapted || adapted.data.complete;
    const working = useTreeCounts ? liveWorking
      : !denied && ws?.current ? liveWorking ?? (ws.hasAgents ? ws.workingAgents : null) : null;
    const tabs = useTreeCounts ? { ...ws?.tabs, agents: working ?? undefined } : ws?.tabs;
    S.patchWorkTabsInPlace(hostEl, 'agents', denied ? undefined : tabs);

    let statusText = 'not read';
    let tone = 'ok';
    if (denied) {
      statusText = 'authorization required';
      tone = 'danger';
    } else if (awaitingRestore) {
      statusText = 'waiting for current snapshot';
      tone = 'warn';
    } else if (adapted) {
      const isStale = adapted.stale || agentsRefreshFailed;
      statusText = isStale
        ? (adapted.snapshotAt ? `showing ${adapted.snapshotAt} · stale` : 'stale')
        : (adapted.snapshotAt ? `snapshot ${adapted.snapshotAt}` : 'not read');
      tone = isStale ? 'warn' : 'ok';
    } else if (agentsRefreshFailed) {
      statusText = 'not read';
      tone = 'warn';
    }

    syncWorkTopBar(hostEl, {
      subject: 'agents',
      status: statusText,
      tone,
      working,
      inbox: !denied && ws && !ws.unavailable ? ws.inbox : { cards: [], posts: [] },
      atMs: reader?.getState?.()?.lastGoodAtMs,
      readerState: reader?.getState?.(),
      authDenied: denied,
      unavailable: Boolean(!ws || ws.unavailable),
    });
  };

  const cancelAgentsRead = () => {
    agentsGen++;
    agentsController?.abort();
    agentsController = null;
  };

  const clearVisit = () => {
    teardownStream();
    cancelAgentsRead();
    departedReceivers.clear();
    seenRowIds.clear();
    seenSignalIds.clear();
    lastRenderSig = '';
    lastLayoutGeo = '';
    adapted = null;
    lastWorkState = null;
    awaitingBoardRestore = true;
    selectedId = null;
    logRows = [];
    logMeta = [];
    io?.disconnect();
    if (map) {
      map.cfg.onSelect = null;
      map.root._am = null;
      map = null;
    }
    closeWorkInbox(page);
    hostEl.querySelector('[data-am-split]')?.remove();
    hostEl.querySelector('[data-am-error]')?.remove();
  };

  const clearForAuthDenial = () => {
    if (agentsAuthDenied) return;
    agentsAuthDenied = true;
    clearInterval(refreshTimer);
    reader.dispose();
    clearVisit();
    renderAuthDenial();
  };

  const renderAuthDenial = () => {
    const id = parseAgentIdFromPath(window.location.pathname);
    const href = id ? agentPathForId(id) : AGENT_ROUTE;
    hostEl.querySelector('[data-am-error]')?.remove();
    hostEl.append(S.nodes(
      '<div class="am-split no-drw" data-am-error data-am-auth-denied="1"><div class="am-main">'
      + '<div class="empty"><b>Session authorization required</b><span>Sign in again or reload to view the Agent Map.</span>'
      + `<a class="btn sm" href="${C.esc(href)}" data-am-reload data-focus-id="am-reload">Reload</a></div>`
      + '</div></div>',
    ));
    hostEl.removeAttribute('aria-busy');
    syncChrome();
  };

  const syncDrawer = (id, { relayout = true, model = null } = {}) => {
    if (!isConnected() || !adapted) return;
    const savedFocus = captureFocus(hostEl);
    const split = hostEl.querySelector('[data-am-split]');
    const sheetPos = hostEl.querySelector('[data-am-sheet]');
    if (!split || !sheetPos) return;
    const M = model || map?.M || A.amModel(adapted.data);
    const valid = id && M.byId.has(id) ? id : null;
    selectedId = valid;
    const previousSheet = sheetPos.querySelector('[data-am-drawer]');
    const sheetScroll = previousSheet?.dataset.agentId === valid ? previousSheet.scrollTop : 0;

    for (const old of split.querySelectorAll(':scope > [data-am-drawer]')) old.remove();
    sheetPos.replaceChildren();

    const side = isSideDrawer();
    split.classList.toggle('no-drw', !(valid && side));
    if (valid) {
      const markup = buildDrawerMarkup(C, A, M, valid, {
        metaMap: adapted.meta,
        issueNames: adapted.issueNames,
        logRows,
        snapshotAt: adapted.snapshotAt,
        sheet: !side,
        stale: agentsRefreshFailed,
      });
      if (side) split.append(S.nodes(markup));
      else {
        sheetPos.append(S.nodes(markup));
        sheetPos.firstElementChild.scrollTop = sheetScroll;
      }
    }
    restoreFocus(hostEl, savedFocus);
    if (relayout && map) scheduleRelayout();
  };

  const scheduleRelayout = () => {
    if (!isConnected() || !map) return;
    if (relayoutRaf !== null) cancelAnimationFrame(relayoutRaf);
    relayoutRaf = requestAnimationFrame(() => {
      relayoutRaf = null;
      if (!isConnected() || !map) return;
      const savedFocus = captureFocus(hostEl);
      const { H, touch, top, hb } = computeGeometry();
      map.cfg.H = H;
      map.cfg.touch = touch;
      map.cfg.chrome = top;
      map.cfg.hb = hb;
      map.hb = hb;
      map.layout();
      restoreFocus(hostEl, savedFocus);
    });
  };

  const findLogInsertIndex = (seq, replay) => {
    if (Number.isSafeInteger(seq)) {
      for (let i = 0; i < logMeta.length; i++) {
        const existingSeq = logMeta[i]?.seq;
        if (Number.isSafeInteger(existingSeq)) {
          if (seq > existingSeq) return i;
        } else if (!replay) {
          return i;
        }
      }
      return logMeta.length;
    }
    return replay ? logRows.length : 0;
  };

  const renderLogDom = (newIdx = -1) => {
    const logEl = hostEl.querySelector('[data-am-log]');
    if (!logEl || !map) return;
    if (newIdx === 0 && logRows.length > 0) {
      logEl.querySelector('.empty')?.remove();
      const hd = logEl.querySelector('.panel-hd');
      const rowFrag = S.nodes(buildLogRowMarkup(C, A, map.M, logRows[0], true));
      if (hd) hd.after(rowFrag);
      else logEl.append(rowFrag);
      const rows = logEl.querySelectorAll('.am-log-row');
      for (let i = LOG_CAP; i < rows.length; i++) rows[i].remove();
    } else {
      logEl.replaceWith(S.nodes(buildLogMarkup(C, A, map.M, logRows)));
    }
  };

  const insertLogRow = (entry, meta = {}, { isNew = false, replay = false, syncDom = true } = {}) => {
    if (!isConnected()) return false;
    const key = meta.key || '';
    const seq = Number.isSafeInteger(meta.seq) && meta.seq >= 0 ? meta.seq : null;
    const seqKey = seq !== null ? 'seq:' + seq : '';
    if (seenRowIds.has(key, seqKey)) return false;
    seenRowIds.remember(key, seqKey);

    const idx = findLogInsertIndex(seq, replay);
    if (idx >= LOG_CAP) return false;

    logRows.splice(idx, 0, entry);
    logMeta.splice(idx, 0, {
      key,
      seq,
      proof: meta.proof || '',
      fromSnapshot: Boolean(meta.fromSnapshot),
    });
    if (logRows.length > LOG_CAP) {
      logRows.length = LOG_CAP;
      logMeta.length = LOG_CAP;
    }
    if (syncDom) {
      renderLogDom(isNew && idx === 0 ? 0 : -1);
      if (selectedId && (entry[1] === selectedId || adapted?.meta?.get(selectedId)?.rawNode === entry[1])) {
        syncDrawer(selectedId, { relayout: false });
      }
    }
    return true;
  };

  const observeMapVisibility = () => {
    if (!isConnected()) return;
    const amEl = hostEl.querySelector('.am3');
    if (!amEl || typeof window.IntersectionObserver !== 'function') {
      inView = true;
      syncPlayState();
      return;
    }
    if (io) io.disconnect();
    io = new window.IntersectionObserver(entries => {
      if (!isConnected()) return;
      for (const entry of entries) {
        inView = entry.isIntersecting;
        syncPlayState();
      }
    }, { threshold: 0.05 });
    io.observe(amEl);
  };

  const clearSelection = () => {
    syncDrawer(null, { relayout: false });
    const { W, H, touch, top, hb } = computeGeometry();
    lastLayoutGeo = `${W}:${H}:${touch ? 1 : 0}:`;
    if (map) {
      map.sel = null;
      map.cfg.sel = null;
      map.cfg.H = H;
      map.cfg.touch = touch;
      map.cfg.chrome = top;
      map.cfg.hb = hb;
      map.hb = hb;
      map.layout();
    }
    pushAgentUrl(null);
  };

  const syncModelPressed = model => {
    for (const btn of hostEl.querySelectorAll('[data-am-model]')) {
      btn.setAttribute('aria-pressed', String(Boolean(model) && btn.dataset.amModel === model));
    }
  };

  // The Models row follows the current seats; a filter on a model that left the map is cleared.
  const syncLegendModels = M => {
    const body = hostEl.querySelector('.am-legend-body');
    if (!body) return;
    const models = legendModelCounts(M);
    if (map?.modelFilter && !models.some(m => m.model === map.modelFilter)) map.setModelFilter(null);
    const active = map?.modelFilter || null;
    const sig = JSON.stringify([models, active]);
    if (body.dataset.amModelsSig === sig) return;
    const focused = document.activeElement?.closest?.('[data-am-model]');
    const focusedModel = focused && body.contains(focused) ? focused.dataset.amModel : null;
    body.querySelector(':scope > [data-am-models-dt]')?.remove();
    body.querySelector(':scope > [data-am-models]')?.remove();
    const markup = buildLegendModelsMarkup(C, models, active);
    if (markup) body.prepend(S.nodes(markup));
    body.dataset.amModelsSig = sig;
    if (focusedModel) {
      [...body.querySelectorAll('[data-am-model]')].find(b => b.dataset.amModel === focusedModel)?.focus({ preventScroll: true });
    }
  };

  const renderMapView = nextAdapted => {
    const savedFocus = captureFocus(hostEl);
    adapted = nextAdapted;
    const M = A.amModel(adapted.data);
    const prevLogSig = JSON.stringify(logRows);
    if (!adapted.current || adapted.stale) {
      logRows = [];
      logMeta = [];
      seenRowIds.clear();
    } else {
      // Remove previous snapshot rows and any retained rows whose endpoint or occupant proof is no longer valid.
      const keptRows = [];
      const keptMeta = [];
      for (let i = 0; i < logRows.length; i++) {
        const row = logRows[i];
        const meta = logMeta[i] || {};
        if (meta.fromSnapshot) continue;
        const who = row[1];
        const curMeta = who ? adapted.meta.get(who) : null;
        if (!who || isLogEndpointDisallowed(curMeta) || adapted.lookup.goneNodes.has(who)
            || resolveCommsEndpoint(who, adapted.lookup) !== who) continue;
        const curProof = endpointProofKey(curMeta);
        if (!meta.proof || meta.proof !== curProof) continue;
        keptRows.push(row);
        keptMeta.push(meta);
      }
      logRows = keptRows;
      logMeta = keptMeta;
      seenRowIds.clear();
      for (const m of logMeta) {
        const seqKey = Number.isSafeInteger(m.seq) && m.seq >= 0 ? 'seq:' + m.seq : '';
        seenRowIds.remember(m.key || '', seqKey);
      }
      for (let i = 0; i < adapted.initialLog.length; i++) {
        const snapRow = adapted.initialLog[i];
        const snapWho = snapRow?.[1];
        const snapMeta = snapWho ? adapted.meta.get(snapWho) : null;
        if (!snapWho || isLogEndpointDisallowed(snapMeta) || adapted.lookup.goneNodes.has(snapWho)) continue;
        insertLogRow(snapRow, adapted.initialLogMeta[i], { isNew: false, replay: true, syncDom: false });
      }
    }
    const logChanged = JSON.stringify(logRows) !== prevLogSig;

    syncChrome();
    hostEl.removeAttribute('aria-busy');

    if (!adapted.hasAgents) {
      selectedId = null;
      if (map) {
        map.cfg.onSelect = null;
        map.cfg.onSignal = null;
        if (map.root) map.root._am = null;
        map = null;
      }
      hostEl.querySelector('[data-am-error]')?.remove();
      if (!hostEl.querySelector('[data-am-split][data-am-empty="1"]') || lastRenderSig !== 'empty') {
        hostEl.querySelector('[data-am-split]')?.remove();
        hostEl.append(S.nodes(
          '<div class="am-split no-drw" data-am-split data-am-empty="1"><div class="am-main">'
          + '<div class="empty"><b>No agents reported</b><span>Live agents from the Workboard snapshot will appear here.</span></div>'
          + '<div class="am-sheet-pos" data-am-sheet></div>'
          + `<div class="am-below">${buildLogMarkup(C, A, M, logRows)}${buildLegendMarkup(C, A, M)}</div>`
          + '</div></div>',
        ));
      } else if (logChanged) {
        const logEl = hostEl.querySelector('[data-am-log]');
        if (logEl) logEl.replaceWith(S.nodes(buildLogMarkup(C, A, M, logRows)));
      }
      lastRenderSig = 'empty';
      lastLayoutGeo = '';
      restoreFocus(hostEl, savedFocus);
      return;
    }

    const { W, H, touch, top, hb } = computeGeometry();
    const validSel = resolveSelectionId(parseAgentIdFromPath(window.location.pathname), M, adapted.lookup);
    selectedId = validSel;

    const nextSig = JSON.stringify(adapted.data);
    const nextGeo = `${W}:${H}:${touch ? 1 : 0}:${validSel || ''}`;
    const unchanged = Boolean(map && nextSig === lastRenderSig && nextGeo === lastLayoutGeo);

    hostEl.querySelector('[data-am-error]')?.remove();
    let mountedShell = false;
    if (!hostEl.querySelector('[data-am-split] .am3')) {
      hostEl.querySelector('[data-am-split]')?.remove();
      const side = isSideDrawer();
      const shellHtml = `<div class="am-split${validSel && side ? '' : ' no-drw'}" data-am-split>`
        + `<div class="am-main">`
        + `<div class="am3" data-identity="agent-map" data-am3="1" data-am-live="1"></div>`
        + `<div class="am-sheet-pos" data-am-sheet></div>`
        + `<div class="am-below">${buildLogMarkup(C, A, M, logRows)}${buildLegendMarkup(C, A, M)}</div>`
        + `</div></div>`;
      hostEl.append(S.nodes(shellHtml));
      mountedShell = true;
    } else if (!unchanged) {
      const logEl = hostEl.querySelector('[data-am-log]');
      if (logEl) logEl.replaceWith(S.nodes(buildLogMarkup(C, A, M, logRows)));
    }

    const amEl = hostEl.querySelector('.am3');
    // R4: skip map.layout() on unchanged polls so running animations, pills, and focus are untouched.
    if (unchanged) {
      if (logChanged) {
        const logEl = hostEl.querySelector('[data-am-log]');
        if (logEl) logEl.replaceWith(S.nodes(buildLogMarkup(C, A, M, logRows)));
      }
      if (validSel) syncDrawer(validSel, { relayout: false, model: M });
      restoreFocus(hostEl, savedFocus);
      return;
    }

    lastRenderSig = nextSig;
    lastLayoutGeo = nextGeo;
    syncDrawer(validSel, { relayout: false, model: M });
    amEl.dataset.am3 = JSON.stringify({ sel: validSel, hb, H, chrome: top, touch, live: true });

    if (map && map.root === amEl) {
      map.data = structuredClone(adapted.data);
      map.full = null;
      map.sel = validSel;
      map.cfg.data = adapted.data;
      map.cfg.sel = validSel;
      map.cfg.H = H;
      map.cfg.touch = touch;
      map.cfg.chrome = top;
      map.cfg.hb = hb;
      map.hb = hb;
      map.layout();
    } else {
      if (map) {
        map.cfg.onSelect = null;
        map.cfg.onSignal = null;
      }
      const cfg = {
        data: adapted.data,
        sel: validSel,
        signals: [],
        detail: null,
        hb,
        H,
        chrome: top,
        touch,
        live: true,
        uid: 1,
        onSelect: id => {
          if (!canRead() || awaitingRestore) return;
          if (id && adapted.lookup.inertNodes.has(id)) {
            if (map) {
              map.sel = null;
              map.layout();
            }
            return;
          }
          lastLayoutGeo = `${computeGeometry().W}:${computeGeometry().H}:${isTouchNow() ? 1 : 0}:${id || ''}`;
          pushAgentUrl(id);
          syncDrawer(id, { relayout: true });
        },
        onSignal: null,
        onModelFilter: model => syncModelPressed(model),
      };
      A.amMeasure();
      map = new A.AgentMap(amEl, cfg);
      const barBefore = amEl.querySelector('.am3-bar')?.offsetHeight || 0;
      decorateDetailControls(amEl);
      const compactChanged = syncDetailBarCompact(amEl);
      // The pinned engine finishes packets asynchronously. Check the receiver again on landing.
      const instance = map;
      const drawPill = instance.pill.bind(instance);
      instance.pill = (id, ...args) => {
        if (map === instance && canLand(id)) drawPill(id, ...args);
      };
      const origLayout = map.layout.bind(map);
      if (compactChanged || (amEl.querySelector('.am3-bar')?.offsetHeight || 0) !== barBefore) {
        origLayout();
        syncDetailBarCompact(amEl);
      }
      map.layout = (...args) => {
        if (!isConnected()) return;
        const focusBefore = captureFocus(hostEl);
        syncDetailBarCompact(amEl);
        const measuredBarH = amEl.querySelector('.am3-bar')?.offsetHeight || 0;
        let res = origLayout(...args);
        const changedAfter = syncDetailBarCompact(amEl);
        const finalBarH = amEl.querySelector('.am3-bar')?.offsetHeight || 0;
        if (changedAfter || finalBarH !== measuredBarH) {
          res = origLayout(...args);
          syncDetailBarCompact(amEl);
        }
        syncLiveCardHrefs(map);
        restoreFocus(hostEl, focusBefore);
        return res;
      };
      syncLiveCardHrefs(map);
      amEl._am = map;
    }
    syncLegendModels(M);

    restoreFocus(hostEl, savedFocus);
    if (mountedShell) observeMapVisibility();
    syncPlayState();
  };

  const renderLoadError = () => {
    if (!canRead()) return;
    hostEl.removeAttribute('aria-busy');
    // Never blank an already drawn map on refresh failure.
    syncChrome();
    if (map && adapted) return;
    if (!hostEl.querySelector('[data-am-error]')) {
      hostEl.append(S.nodes(
        '<div class="am-split no-drw" data-am-error><div class="am-main">'
        + '<div class="empty"><b>Agents snapshot unavailable</b><span>Could not read /api/om?view=agents.</span></div>'
        + '</div></div>',
      ));
    }
  };

  const refreshAgents = async () => {
    if (!canRead() || agentsController) return;
    const gen = ++agentsGen;
    const controller = new AbortController();
    agentsController = controller;
    try {
      const doc = await guardedGetJson('/api/om?view=agents', csrf, controller.signal);
      if (!canRead() || gen !== agentsGen) return;
      if (doc?.ok !== true || !Array.isArray(doc.tab?.agents)) throw new Error('Invalid Agents snapshot');
      const build = doc.tab.build;
      // The board and roster are published separately. Keep the last complete tree through a roster read failure.
      if (build?.roster_unavailable === true || (adapted?.rosterAt && build?.board_at === adapted.boardAt
          && (!build.roster_at || build.roster_at < adapted.rosterAt))) {
        agentsRefreshFailed = true;
        teardownStream();
        renderLoadError();
        return;
      }
      const next = adaptBoardToMap(doc, { CEUI: C });
      if (awaitingRestore && (!next.current || doc.tab.build?.stale !== false)) {
        renderLoadError();
        return;
      }
      awaitingRestore = false;
      agentsRefreshFailed = false;
      if (!next.current || !next.hasAgents) teardownStream();
      applyDepartedReceivers(next, departedReceivers);
      for (const [animation, { to, key }] of flights) {
        const receiver = next.meta.get(to);
        if (!receiver || receiverKey(receiver) !== key || resolveCommsEndpoint(to, next.lookup) !== to) animation.cancel();
      }
      renderMapView(next);
      hostEl.querySelector('[data-priority-queue]')?.remove();
      const priorityQueue = renderPriorityQueue(doc.tab.priority_queue, C);
      if (priorityQueue) hostEl.append(S.nodes(priorityQueue));
      connectStream();
    } catch (error) {
      if (isAbortError(error) || !canRead() || gen !== agentsGen) return;
      if (isAuthStatus(error?.status)) {
        clearForAuthDenial();
        return;
      }
      agentsRefreshFailed = true;
      if (selectedId) syncDrawer(selectedId, { relayout: false });
      renderLoadError();
    } finally {
      if (agentsController === controller) agentsController = null;
    }
  };

  const handleCommsEvent = ev => {
    if (!map || !canStream()) return;
    const adaptedEv = adaptCommsEvent(ev, adapted.lookup, adapted.data.director?.id || 'director');
    if (!adaptedEv) return;
    const seqVal = Number.isSafeInteger(adaptedEv.seq) && adaptedEv.seq >= 0 ? adaptedEv.seq : null;
    const seqKey = seqVal !== null ? 'seq:' + seqVal : '';
    const dedupKey = adaptedEv.id || seqKey;

    const primaryWho = adaptedEv.primaryId || '';
    const primaryProof = primaryWho ? endpointProofKey(adapted.meta.get(primaryWho)) : '';

    // R4 (a7.3): only primaryWho proven by resolveLogEndpoint may render a row, whatever the replay flag.
    if (primaryWho) {
      const logEntry = [
        adaptedEv.time,
        primaryWho,
        adaptedEv.kind,
        adaptedEv.dir,
        adaptedEv.msg,
        adaptedEv.logLabel,
        adaptedEv.logRole,
      ];
      insertLogRow(
        logEntry,
        { key: dedupKey, seq: seqVal, proof: primaryProof, fromSnapshot: false },
        { isNew: !adaptedEv.replay, replay: adaptedEv.replay },
      );
    } else if (!adaptedEv.replay) {
      seenRowIds.remember(dedupKey, seqKey);
    }

    // Match train's SSE signal identity and remember replays without seeding from snapshot rows.
    const signalKey = adaptedEv.id || (adaptedEv.seq !== null ? 'seq:' + adaptedEv.seq : '');
    if (signalKey) {
      if (seenSignalIds.has(signalKey, '')) return;
      seenSignalIds.remember(signalKey, '');
    }
    if (adaptedEv.replay) return;

    // R3 (#760): a signal lands ONLY on its exact drawn receiver; otherwise it ends without a pill.
    if (!canLand(adaptedEv.toId)) return;

    if (receiverDrawn(adaptedEv.fromId)) {
      const lastPacket = map.sig.lastElementChild;
      map.signal({
        from: adaptedEv.fromId,
        to: adaptedEv.toId,
        kind: adaptedEv.kind,
        text: adaptedEv.text,
        dir: adaptedEv.dir,
        msg: adaptedEv.msg,
        logWho: adaptedEv.logWho,
        logLabel: adaptedEv.logLabel,
        logRole: adaptedEv.logRole,
        time: adaptedEv.time,
      });
      const packet = map.sig.lastElementChild;
      if (packet && packet !== lastPacket) {
        for (const animation of packet.getAnimations({ subtree: true })) {
          flights.set(animation, { to: adaptedEv.toId, key: receiverKey(adapted.meta.get(adaptedEv.toId)) });
          const forget = () => flights.delete(animation);
          animation.finished.then(forget, forget);
        }
      }
    } else {
      map.pill(adaptedEv.toId, adaptedEv.kind, adaptedEv.text, LIVE_PILL_STAY_MS, '');
      const el = map.els.get(adaptedEv.toId);
      if (el) { el.classList.remove('is-hit'); void el.offsetWidth; el.classList.add('is-hit'); }
    }
  };

  const connectStream = () => {
    if (es || !canStream() || typeof window.EventSource !== 'function') return;
    const stream = new window.EventSource('/api/om/comms/stream?limit=30');
    es = stream;
    const isCurrent = () => es === stream && canStream();
    stream.onopen = () => {
      if (isCurrent() && hadStreamDisconnect) {
        hadStreamDisconnect = false;
        refreshAgents();
      }
    };
    stream.onmessage = event => {
      if (!isCurrent()) return;
      let message;
      try {
        message = JSON.parse(event.data);
      } catch {
        return;
      }
      handleCommsEvent(message);
    };
    stream.addEventListener('roster', event => {
      if (!isCurrent()) return;
      let roster;
      try {
        roster = JSON.parse(event.data);
      } catch {
        return;
      }
      const fenced = fenceDepartedReceivers(adapted, roster, departedReceivers);
      if (fenced.length) {
        const fencedSet = new Set(fenced);
        for (const id of fenced) {
          cancelFlights(id);
          map?.els.get(id)?.classList.remove('is-hit');
          for (const pill of map?.canvas.querySelectorAll('.am3-pill') || []) {
            if (pill.dataset.to === id) pill.remove();
          }
        }
        const keptRows = [];
        const keptMeta = [];
        for (let i = 0; i < logRows.length; i++) {
          const who = logRows[i]?.[1];
          if (who && (fencedSet.has(who) || adapted.lookup.goneNodes.has(who))) continue;
          keptRows.push(logRows[i]);
          keptMeta.push(logMeta[i]);
        }
        if (keptRows.length !== logRows.length) {
          logRows = keptRows;
          logMeta = keptMeta;
          seenRowIds.clear();
          for (const m of logMeta) {
            const seqKey = Number.isSafeInteger(m.seq) && m.seq >= 0 ? 'seq:' + m.seq : '';
            seenRowIds.remember(m.key || '', seqKey);
          }
          renderLogDom(-1);
          if (selectedId && (fencedSet.has(selectedId) || adapted.lookup.goneNodes.has(selectedId))) {
            syncDrawer(selectedId, { relayout: false });
          }
        }
      }
    });
    stream.onerror = () => {
      if (!isCurrent()) return;
      // EventSource reconnects transient network errors itself. A terminal refusal has no exposed HTTP status.
      if (stream.readyState === window.EventSource.CLOSED) clearForAuthDenial();
      else hadStreamDisconnect = true;
    };
  };

  const reader = createWorkReader({
    csrf,
    isConnected,
    onChange: (readerState, nowMs) => {
      if (!canRead()) return;
      if (readerState.authDenied) {
        clearForAuthDenial();
        return;
      }
      // Answers can notify the page while the reader still holds the previous visit's board.
      if (awaitingBoardRestore && readerState.boardState !== 'ok') return;
      const workState = extractBoardWorkState(readerState.boardPayload, readerState.answersPayload, nowMs, {
        authDenied: readerState.authDenied || agentsAuthDenied,
        readFailed: readerState.readFailed,
        answersFailed: readerState.answersFailed,
        answersPending: readerState.needsFreshAnswers && readerState.answersInFlight,
      });
      if (awaitingBoardRestore && !workState.current) return;
      awaitingBoardRestore = false;
      lastWorkState = workState;
      syncChrome();
    },
    onStatusChange: () => {
      syncChrome();
    },
  });

  bindWorkTopBar(page, {
    getState: () => awaitingRestore ? null : lastWorkState,
    isConnected,
    onInboxLink: () => {
      teardownStream();
      return false;
    },
  });
  hostEl.addEventListener('click', e => {
    if (!isConnected()) return;
    const target = e.target.closest ? e.target : e.target.parentElement;
    if (!target) return;
    // Close the stream before this document leaves. Modified clicks keep it open here.
    if (target.closest('.sub-tabs a[href]') && !e.defaultPrevented
        && e.button === 0 && !e.metaKey && !e.ctrlKey && !e.shiftKey && !e.altKey) {
      teardownStream();
      return;
    }
    if (canRead() && target.closest('[data-am-close]')) {
      e.preventDefault();
      clearSelection();
      return;
    }
    const modelBtn = target.closest('[data-am-model]');
    if (modelBtn && map && canRead()) {
      e.preventDefault();
      map.setModelFilter(modelBtn.dataset.amModel);
    }
  });

  hostEl.addEventListener('keydown', e => {
    if (!isConnected()) return;
    if (canRead() && e.key === 'Escape' && selectedId) {
      e.preventDefault();
      clearSelection();
    } else if (canRead() && e.key === 'Escape' && map?.modelFilter) {
      e.preventDefault();
      map.setModelFilter(null);
    }
  });

  const onPopState = () => {
    if (!isConnected()) return;
    const nextId = parseAgentIdFromPath(window.location.pathname);
    if (agentsAuthDenied) renderAuthDenial();
    if (!map || !adapted) return;
    const model = A.amModel(adapted.data);
    const valid = resolveSelectionId(nextId, model, adapted.lookup);
    // Apply side-drawer geometry before relayout so AgentMap.layout() measures the updated stage width.
    syncDrawer(valid, { relayout: false, model });
    const { W, H, touch, top, hb } = computeGeometry();
    lastLayoutGeo = `${W}:${H}:${touch ? 1 : 0}:${valid || ''}`;
    map.sel = valid;
    map.cfg.sel = valid;
    map.cfg.H = H;
    map.cfg.touch = touch;
    map.cfg.chrome = top;
    map.cfg.hb = hb;
    map.hb = hb;
    map.layout();
  };

  const onPageHide = () => {
    if (!canRead()) return;
    pageHidden = true;
    awaitingRestore = true;
    clearVisit();
    reader.evictForPageHide();
    hostEl.setAttribute('aria-busy', 'true');
    syncChrome();
  };

  const onPageShow = event => {
    if (!isConnected() || agentsAuthDenied || (!event?.persisted && !pageHidden)) return;
    awaitingRestore = true;
    if (!pageHidden) clearVisit();
    pageHidden = false;
    hostEl.setAttribute('aria-busy', 'true');
    syncChrome();
    reader.handlePageShow(event);
    refreshAgents();
  };

  const onVisibilityChange = () => {
    if (!isConnected()) return;
    syncPlayState();
  };

  window.addEventListener('popstate', onPopState);
  window.addEventListener('pagehide', onPageHide);
  window.addEventListener('pageshow', onPageShow);
  document.addEventListener('visibilitychange', onVisibilityChange);
  reducedMotion.addEventListener?.('change', syncPlayState);

  if (typeof window.ResizeObserver === 'function') {
    let lastSide = isSideDrawer();
    let lastWidth = root.offsetWidth || window.innerWidth || 1440;
    ro = new window.ResizeObserver(() => {
      if (!isConnected() || !map) return;
      const nowSide = isSideDrawer();
      const nowWidth = root.offsetWidth || window.innerWidth || 1440;
      if (nowSide !== lastSide) {
        lastSide = nowSide;
        syncDrawer(selectedId, { relayout: false });
      }
      if (Math.abs(nowWidth - lastWidth) >= 1) {
        lastWidth = nowWidth;
        scheduleRelayout();
      }
    });
    ro.observe(root);
  }

  const dispose = () => {
    if (disposed) return;
    disposed = true;
    teardownStream();
    clearInterval(refreshTimer);
    refreshTimer = null;
    agentsController?.abort();
    agentsController = null;
    if (relayoutRaf !== null) {
      cancelAnimationFrame(relayoutRaf);
      relayoutRaf = null;
    }
    io?.disconnect();
    io = null;
    ro?.disconnect();
    ro = null;
    window.removeEventListener('popstate', onPopState);
    window.removeEventListener('pagehide', onPageHide);
    window.removeEventListener('pageshow', onPageShow);
    document.removeEventListener('visibilitychange', onVisibilityChange);
    reducedMotion.removeEventListener?.('change', syncPlayState);
    reader.dispose();
    if (map) {
      map.cfg.onSelect = null;
      map.cfg.onSignal = null;
      if (map.root) map.root._am = null;
      map = null;
    }
  };

  syncChrome();

  // Wait for served font before first map measure & draw so AM_CH matches SourceCodeVF.
  return Promise.all([
    reader.refresh(),
    document.fonts.ready.then(() => refreshAgents()),
  ]).then(() => {
    if (!isConnected()) {
      dispose();
      return;
    }
    if (agentsAuthDenied) return;
    observeMapVisibility();
    refreshTimer = setInterval(() => {
      if (!isConnected()) {
        dispose();
        return;
      }
      if (document.hidden || !canRead()) return;
      reader.refresh();
      refreshAgents();
    }, REFRESH_MS);
  });
}

globalThis.CEAgents = Object.freeze({
  parseAgentIdFromPath,
  agentPathForId,
  validateAgentId,
  canonicalNodeId,
  dashboardIssueHref,
  validateRole,
  validateState,
  validateEffort,
  validateSeatAbsence,
  validateStateSince,
  cleanEmptySinceTip,
  resolveSelectionId,
  adaptBoardToMap,
  fenceDepartedReceivers,
  resolveCommsEndpoint,
  normalizeSignalKind,
  adaptCommsEvent,
  buildLegendMarkup,
  buildDrawerMarkup,
  buildLogMarkup,
  buildLogRowMarkup,
  mountAgents,
});

if (typeof window !== 'undefined' && window.CESite && typeof window.CESite.mount === 'function'
    && typeof window.CESite.nodes === 'function') {
  window.CESite.mount('agents-page', mountAgents);
}
