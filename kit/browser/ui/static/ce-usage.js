// Usage page adapter (renovation slice U, #786; BUILD-FIDELITY §1.4, §2.7, §7).
// Renders provider quota gauges (Claude, OpenAI Codex, Antigravity 2 pools) and the
// fluid daily percentage-point chart via CEUI.barChart. All carried markup enters the
// DOM exclusively through CESite.nodes(); this module contains no HTML sinks.
(() => {
  'use strict';
  const C = window.CEUI;
  const site = window.CESite;
  const DOW_FMT = new Intl.DateTimeFormat('en-US', { weekday: 'short', timeZone: 'Asia/Shanghai' });
  const DATE_FMT = new Intl.DateTimeFormat('en-US', { month: 'short', day: 'numeric', timeZone: 'Asia/Shanghai' });
  const CLOCK_FMT = new Intl.DateTimeFormat('en-GB', {
    hour: '2-digit', minute: '2-digit', hour12: false, timeZone: 'Asia/Shanghai',
  });
  const DAY_KEY_RE = /^\d{4}-\d{2}-\d{2}$/;
  const PROVIDERS = new Set(['claude', 'codex', 'antigravity']);
  const SEAT_ORDER = ['analysts', 'leads', 'director'];
  const SEAT_NAMES = { analysts: 'Analysts', leads: 'Leads', director: 'Director' };
  const AGY_POOLS = ['agy-gemini', 'agy-claude'];
  const PARTIAL_KEYS = new Set(['claude', 'codex', 'agy_gemini', 'agy_claude', 'antigravity']);
  const HOLD_STATES = new Set(['paused', 'soft_drained']);
  const STATES = new Set(['ok', 'stale', 'error', 'invalid', 'expired', 'missing', 'unavailable']);
  const SOURCES = new Set(['orca-account-list', 'orca', 'agy-usage', 'exact', 'pod-orca']);
  // Legacy om.js semantics: controller caches a failed Tailscale whois for 5 s; confirm once at 5.25 s.
  const AUTH_RETRY_MS = 5250;
  const isDenied = err => err?.status === 401 || err?.status === 403;
  const FORECAST_NOTE = 'The dashed part of each bar is the forecast: where the bar will stand at the reset if the last 6 hours\u2019 rate holds. It is an estimate; the solid part is measured.';
  const FORECAST_SPEED_NOTE = 'The dashed part of each bar is the forecast: where the bar will stand at the reset if the last 6 hours\u2019 rate holds. Speed now is the average over the last 15 minutes.';

  // ---- adapter boundary validators ----
  const isNum = v => typeof v === 'number' && Number.isFinite(v);
  const tokenCount = v => Number.isSafeInteger(v) && v >= 0 ? v : null;
  const amount = v => isNum(v) && v >= 0 ? v : null;
  const clampPct = v => Math.max(0, Math.min(100, v));
  const safeText = (v, maxLen = 160) => (typeof v === 'string' ? v.slice(0, maxLen) : '');
  const parseTime = v => {
    if (typeof v === 'number' && Number.isFinite(v)) return v;
    if (typeof v !== 'string' || !v || v.length > 64) return NaN;
    const ms = Date.parse(v);
    return Number.isFinite(ms) ? ms : NaN;
  };
  const fmtDowClock = ms => (Number.isFinite(ms) ? `${DOW_FMT.format(ms)} ${CLOCK_FMT.format(ms)}` : '');
  const fmtAhead = (ms, now) => {
    if (!Number.isFinite(ms)) return '';
    if (Number.isFinite(now) && ms >= now && ms - now < 7 * 86400e3) return fmtDowClock(ms);
    return DATE_FMT.format(ms);
  };
  const fmtClock = ms => (Number.isFinite(ms) ? CLOCK_FMT.format(ms) : '');
  const fmtDur = ms => {
    if (!Number.isFinite(ms) || ms <= 0) return '0m';
    const mins = Math.round(ms / 60000);
    const h = Math.floor(mins / 60);
    const m = mins % 60;
    if (h >= 24) return `${Math.round(h)}h`;
    return h > 0 ? `${h}h ${m}m` : `${m}m`;
  };

  const validateWindow = raw => {
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
    const used = isNum(raw.used_percent) ? clampPct(raw.used_percent) : null;
    return {
      used_percent: used,
      resets_at: parseTime(raw.resets_at),
      expired: raw.expired === true,
    };
  };

  const validateForecast = raw => {
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
    if (!isNum(raw.used) || !isNum(raw.rate) || !isNum(raw.resetIn)) return null;
    const used = clampPct(raw.used);
    const rate = Math.max(0, raw.rate);
    const resetIn = Math.max(0, raw.resetIn);
    const outBefore = typeof raw.outBefore === 'boolean' ? raw.outBefore : null;
    const atReset = isNum(raw.atReset) ? clampPct(raw.atReset) : null;
    return {
      used,
      stop: isNum(raw.stop) ? clampPct(raw.stop) : null,
      rate,
      resetIn,
      outBefore,
      atReset,
      reset: safeText(raw.reset, 40),
      out: safeText(raw.out, 40),
      before: safeText(raw.before, 24),
    };
  };

  const validateHold = raw => {
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
    if (typeof raw.state !== 'string' || !HOLD_STATES.has(raw.state)) return null;
    const reason = safeText(raw.reason, 160).trim();
    return {
      state: raw.state,
      reason: reason || null,
      until: parseTime(raw.until),
    };
  };

  const validatePool = (poolId, raw) => {
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
      return {
        pool: poolId, group: '', source: 'orca', state: 'missing', available: false, stale: true,
        code: '', fresh_until: NaN, weekly: null, session: null, paused: false, soft_drained: false, holds: null, forecast: null,
      };
    }
    const state = STATES.has(raw.state) ? raw.state : 'missing';
    const source = SOURCES.has(raw.source) ? raw.source : 'orca';
    const holds = Array.isArray(raw.holds)
      ? raw.holds.slice(0, 16).map(validateHold).filter(Boolean)
      : null;
    return {
      pool: poolId,
      group: safeText(raw.group, 80),
      source,
      state,
      available: raw.available === true,
      stale: raw.stale === true,
      code: safeText(raw.code, 64),
      fresh_until: parseTime(raw.fresh_until),
      weekly: validateWindow(raw.weekly),
      session: validateWindow(raw.session),
      paused: raw.paused === true,
      soft_drained: raw.soft_drained === true,
      holds,
      forecast: validateForecast(raw.forecast),
    };
  };

  const validateProvider = raw => {
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
    const provider = typeof raw.provider === 'string' && PROVIDERS.has(raw.provider) ? raw.provider : '';
    if (!provider) return null;
    const state = STATES.has(raw.state) ? raw.state : 'missing';
    const source = SOURCES.has(raw.source) ? raw.source : 'orca-account-list';
    const pools = {};
    if (provider === 'antigravity' && raw.pools && typeof raw.pools === 'object' && !Array.isArray(raw.pools)) {
      for (const id of AGY_POOLS) pools[id] = validatePool(id, raw.pools[id]);
    }
    const rc = raw.reset_credits && typeof raw.reset_credits === 'object' && !Array.isArray(raw.reset_credits)
      ? {
        available_count: isNum(raw.reset_credits.available_count) ? Math.max(0, Math.round(raw.reset_credits.available_count)) : null,
      }
      : null;
    return {
      provider,
      state,
      available: typeof raw.available === 'boolean' ? raw.available : null,
      stale: raw.stale === true,
      code: safeText(raw.code, 64),
      used_percent: isNum(raw.used_percent) ? clampPct(raw.used_percent) : null,
      resets_at: parseTime(raw.resets_at),
      fresh_until: parseTime(raw.fresh_until),
      weekly: validateWindow(raw.weekly),
      fable_weekly: validateWindow(raw.fable_weekly),
      session: validateWindow(raw.session),
      stop_percent: isNum(raw.stop_percent) ? clampPct(raw.stop_percent) : null,
      reset_credits: rc,
      pools: Object.keys(pools).length ? pools : null,
      source,
      forecast: validateForecast(raw.forecast),
    };
  };

  const validateDay = raw => {
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
    const date = typeof raw.date === 'string' && DAY_KEY_RE.test(raw.date) ? raw.date : '';
    const label = safeText(raw.label, 16);
    if (!date && !label) return null;
    const partial_pools = Array.isArray(raw.partial_pools)
      ? [...new Set(raw.partial_pools.filter(k => typeof k === 'string' && PARTIAL_KEYS.has(k)))]
      : [];
    const gap_spans = {};
    if (raw.gap_spans && typeof raw.gap_spans === 'object' && !Array.isArray(raw.gap_spans)) {
      for (const [k, rawSpans] of Object.entries(raw.gap_spans)) {
        if (!PARTIAL_KEYS.has(k) || !Array.isArray(rawSpans)) continue;
        const valid = [];
        for (const span of rawSpans.slice(0, 3)) {
          if (!Array.isArray(span) || span.length !== 2) continue;
          const a = parseTime(span[0]);
          const b = parseTime(span[1]);
          if (Number.isFinite(a) && Number.isFinite(b) && a < b) valid.push([a, b]);
        }
        if (valid.length) gap_spans[k] = valid;
      }
    }
    return {
      date,
      label: label || DOW_FMT.format(Date.parse(date + 'T12:00:00+08:00')),
      claude_percent: isNum(raw.claude_percent) ? Math.max(0, raw.claude_percent) : null,
      codex_percent: isNum(raw.codex_percent) ? Math.max(0, raw.codex_percent) : null,
      agy_gemini_percent: isNum(raw.agy_gemini_percent) ? Math.max(0, raw.agy_gemini_percent) : null,
      agy_claude_percent: isNum(raw.agy_claude_percent) ? Math.max(0, raw.agy_claude_percent) : null,
      antigravity_percent: isNum(raw.antigravity_percent) ? Math.max(0, raw.antigravity_percent) : null,
      partial: raw.partial === true,
      today: raw.today === true,
      partial_pools,
      gap_spans,
      window_reset: raw.window_reset === true,
      midnight_gap: raw.midnight_gap === true,
      negative_step: raw.negative_step === true,
      reset_ambiguity: raw.reset_ambiguity === true,
    };
  };

  const validateUsage = raw => {
    const src = raw && typeof raw === 'object' && !Array.isArray(raw) ? raw : {};
    const providers = Array.isArray(src.providers)
      ? src.providers.map(validateProvider).filter(Boolean)
      : [];
    const per_day = Array.isArray(src.per_day)
      ? src.per_day.map(validateDay).filter(Boolean).slice(-7)
      : [];
    const histRaw = src.history && typeof src.history === 'object' && !Array.isArray(src.history) ? src.history : {};
    const gaps = Array.isArray(src.gaps) ? src.gaps.map(g => safeText(g, 240)).filter(Boolean) : [];
    return {
      ok: src.ok === true,
      state: STATES.has(src.state) ? src.state : 'unavailable',
      code: safeText(src.code, 64),
      stale: src.stale === true,
      providers,
      per_day,
      history: {
        available: histRaw.available === true,
        stale: histRaw.stale === true,
        code: safeText(histRaw.code, 64),
        sample_count: isNum(histRaw.sample_count) ? Math.max(0, Math.round(histRaw.sample_count)) : 0,
      },
      gaps,
      daily: validateDaily(src.daily),
      tokenUsage: validateTokenUsage(src),
    };
  };

  // #865 daily counts: 14 China days, per provider tokens, $ estimate and cache hit (cache-read ÷ all input).
  const cacheRatio = v => (isNum(v) && v >= 0 && v <= 1 ? v : null);
  const validateDaily = raw => items(raw).slice(-14).map(row => {
    if (!row || typeof row !== 'object' || Array.isArray(row)) return null;
    const date = typeof row.date === 'string' && DAY_KEY_RE.test(row.date) ? row.date : '';
    if (!date) return null;
    const providers = {};
    for (const key of Object.keys(TOKEN_PROVIDERS)) {
      const cell = row.providers && typeof row.providers === 'object' ? row.providers[key] : null;
      const tokens = tokenCount(cell?.tokens);
      providers[key] = {
        tokens,
        usd: tokens === null ? null : amount(cell.usd),
        cache: tokens === null ? null : cacheRatio(cell.cache_hit_ratio),
        partial: cell?.partial === true,
      };
    }
    return { date, partial: row.partial === true, providers };
  }).filter(Boolean);

  const TOKEN_PROVIDERS = {
    claude: { label: 'Claude', short: 'Claude', identity: 'claude' },
    codex: { label: 'OpenAI Codex', short: 'Codex', identity: 'codex' },
    agy: { label: 'Antigravity', short: 'agy', identity: 'antigravity' },
  };
  const items = value => Array.isArray(value) ? value : [];
  const tokenShare = value => Number.isInteger(value) && value >= 0 && value <= 100 ? value : null;
  const validateTokenUsage = src => {
    const api = src.api_value;
    if (!api || typeof src.prices_as_of !== 'string' || !DAY_KEY_RE.test(src.prices_as_of)
        || !Number.isFinite(Date.parse(src.prices_as_of))) return null;
    const providers = Object.keys(TOKEN_PROVIDERS).map(provider => {
      const row = items(api.providers).find(p => p?.provider === provider);
      const tokens = tokenCount(row?.tokens);
      return {
        provider, tokens, usd: tokens > 0 ? amount(row.usd) : null, partial: row?.partial === true,
        cacheWriteUnsplit: tokens > 0 && row?.cache_write_unsplit === true,
        unpriced: items(row?.unpriced).map(m => ({
          model: safeText(m?.model, 96), tokens: tokenCount(m?.tokens),
          attributionMissing: m?.attribution_missing === true,
        })).filter(m => m.model && m.tokens > 0),
        models: tokens > 0 ? items(row?.models).map(m => ({
          model: safeText(m?.model, 96), usd: amount(m?.usd),
        })).filter(m => m.model && m.usd !== null) : [],
        cacheWeek: tokens > 0 && row?.cache && typeof row.cache === 'object' ? cacheRatio(row.cache.cache_hit_ratio) : null,
        // undefined: the reading publishes no 15-minute rate; null: published as not measured.
        output15m: row && Object.hasOwn(row, 'output_tokens_15m')
          ? tokenCount(row.output_tokens_15m) : undefined,
      };
    });
    const summary = src.worktree_summary && typeof src.worktree_summary === 'object' ? src.worktree_summary : {};
    const priced = providers.some(p => p.usd !== null);
    return {
      providers,
      pricesAsOf: DATE_FMT.format(Date.parse(`${src.prices_as_of}T12:00:00+08:00`)),
      total: priced ? amount(api.total_usd) : null,
      leftOut: tokenCount(api.left_out_tokens),
      unattributed: tokenCount(api.unattributed_tokens),
      partial: api.partial === true || providers.some(p => p.partial),
      agyCacheWriteUnsplit: providers.some(p => p.provider === 'agy' && p.usd !== null && p.cacheWriteUnsplit),
      byProject: items(src.by_project).map(row => {
        const kind = ['seat', 'unattributed'].includes(row?.kind) ? row.kind : 'project';
        const seatKey = kind === 'seat' && typeof row.name === 'string' && Object.hasOwn(SEAT_NAMES, row.name) ? row.name : null;
        return {
          seatKey,
          name: kind === 'unattributed' ? 'Unattributed' : safeText(seatKey ? SEAT_NAMES[seatKey] : row?.project, 96),
          usd: priced ? amount(row?.usd) : null,
          kind,
          claude: { tokens: tokenCount(row?.claude_tokens), share: tokenShare(row?.claude_share_percent) },
          codex: { tokens: tokenCount(row?.codex_tokens), share: tokenShare(row?.codex_share_percent) },
          agy: { tokens: tokenCount(row?.agy_tokens), share: tokenShare(row?.agy_share_percent) },
        };
      }).filter(row => row.name && (row.kind === 'seat' || row.claude.tokens > 0 || row.codex.tokens > 0 || row.agy.tokens > 0)),
      topWorktrees: priced ? items(src.top_worktrees).slice(0, 10).map(row => ({
        name: safeText(row?.worktree, 193), usd: amount(row?.usd),
        issue: Number.isSafeInteger(row?.issue) && row.issue > 0 ? row.issue : null,
        issues: items(row?.issues).filter(n => Number.isSafeInteger(n) && n > 0),
        title: safeText(row?.title, 160).trim(),
      })).filter(row => row.name && row.usd !== null) : [],
      taskCount: tokenCount(summary.task_count),
      medianUsd: amount(summary.median_usd),
      tasksPartial: summary.partial === true,
      idle: items(src.idle_projects).map(name => safeText(name, 96)).filter(Boolean),
    };
  };

  // ---- quota freshness / expiry logic ----
  const isExpired = (win, now) => {
    if (!win) return false;
    if (win.expired) return true;
    return Number.isFinite(win.resets_at) && Number.isFinite(now) && win.resets_at <= now;
  };
  const activeWin = (win, now) => (win && win.used_percent !== null && !isExpired(win, now) ? win : null);
  const freshnessExpired = (ent, now) => Number.isFinite(ent?.fresh_until) && ent.fresh_until <= now;
  const isCurrent = (ent, now) => {
    if (!ent) return false;
    if (ent.stale || freshnessExpired(ent, now)) return false;
    if (ent.state && ent.state !== 'ok') return false;
    if (typeof ent.available === 'boolean') return ent.available;
    if (ent.source === 'orca-account-list' || ent.source === 'orca' || ent.source === 'agy-usage') return false;
    return true;
  };
  const isCurrentAux = (ent, now) => {
    if (!ent) return false;
    if (ent.stale || freshnessExpired(ent, now)) return false;
    return !['error', 'invalid', 'stale', 'missing'].includes(ent.state);
  };
  // Shared expired-week and freshness guard for provider cards, top-bar status, and Usage tab badge.
  const currentWeekly = (p, now) => {
    const cur = isCurrent(p, now);
    const wLive = cur ? activeWin(p?.weekly, now) : null;
    const wExpired = isExpired(p?.weekly, now);
    const used = wLive ? wLive.used_percent
      : (cur && !wExpired && !p?.weekly && p?.used_percent !== null ? p.used_percent : null);
    const resetMs = Number.isFinite(wLive?.resets_at) ? wLive.resets_at
      : Number.isFinite(p?.weekly?.resets_at) ? p.weekly.resets_at : p?.resets_at;
    return { cur, wLive, wExpired, used, resetMs };
  };
  const unavailableReason = (ent, now) => {
    if (!ent) return 'Unavailable';
    if (ent.code === 'future_reading') return 'Future-dated reading rejected';
    if (ent.stale || ent.state === 'stale' || freshnessExpired(ent, now)) return 'Reading is stale';
    if (ent.state === 'error' || ent.state === 'invalid') return `Provider reading error (${ent.code || ent.state})`;
    if (ent.state === 'expired') return 'Quota window expired';
    return ent.code ? `Unavailable (${ent.code})` : 'Unavailable';
  };

  // ---- DOM helpers (zero local HTML sinks; carried helpers go through CESite.nodes) ----
  const parseKit = markup => {
    // Carried CEUI.barChart emits inline style="..." attributes for dynamic geometry
    // (--gut, grid-template-columns, bottom, height). Rewrite them to data-ce-style before
    // template parsing and apply via CSSOM so style-src 'self' CSP stays intact with zero errors.
    const safeMarkup = markup.replace(/\sstyle="([^"]*)"/g, ' data-ce-style="$1"');
    const frag = site.nodes(safeMarkup);
    for (const el of frag.querySelectorAll('[data-ce-style]')) {
      const raw = el.getAttribute('data-ce-style') || '';
      el.removeAttribute('data-ce-style');
      for (const decl of raw.split(';')) {
        const idx = decl.indexOf(':');
        if (idx < 0) continue;
        const prop = decl.slice(0, idx).trim();
        const val = decl.slice(idx + 1).trim();
        if (prop && val) el.style.setProperty(prop, val);
      }
    }
    return frag;
  };

  const el = (tag, cls, text) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  };

  const provHeader = (id, label, rightNode) => {
    const top = el('div', 'g-top');
    const title = el('span', 'prov-title');
    title.dataset.identity = id;
    title.append(parseKit(C.provIc(id)), el('span', '', label));
    top.append(title);
    if (rightNode) top.append(rightNode);
    return top;
  };

  const projection = (used, forecast) => {
    if (used === null || !forecast) return null;
    const computed = used + forecast.rate * forecast.resetIn;
    const outBefore = forecast.outBefore !== null
      ? (used < 100 && forecast.outBefore && Boolean(forecast.out))
      : (used < 100 && computed > 100);
    const toRaw = outBefore
      ? 100
      : clampPct(forecast.atReset !== null ? Math.max(used, forecast.atReset) : computed);
    return { ...forecast, toRaw, to: Math.min(100, Math.round(toRaw)), outBefore };
  };

  const buildGaugeBar = ({ identity, used, stop, forecast, key, ariaLabel }) => {
    const bar = el('div', forecast && used !== null ? 'gauge-bar lg has-fc' : 'gauge-bar lg');
    bar.setAttribute('role', 'img');
    bar.setAttribute('aria-label', ariaLabel);
    if (used !== null) {
      const fill = el('div', 'gauge-fill');
      if (identity) fill.dataset.identity = identity;
      fill.style.width = `${used}%`;
      bar.append(fill);
    }
    if (forecast && used !== null) {
      const { to, toRaw, outBefore } = forecast;
      bar.dataset.fc = key;
      bar.dataset.fcTo = String(to);
      if (toRaw > used) {
        const fc = el('div', outBefore ? 'gauge-fc is-out' : 'gauge-fc');
        if (identity) fc.dataset.identity = identity;
        fc.style.left = `${used}%`;
        fc.style.width = `${toRaw - used}%`;
        const tip = outBefore
          ? `At this rate: 100% on ${forecast.out} \u00b7 ${forecast.rate.toFixed(1)} points an hour over the last 6 h`
          : `At this rate: ${to}% at the reset \u00b7 ${forecast.rate.toFixed(1)} points an hour over the last 6 h`;
        fc.dataset.tip = tip;
        bar.append(fc);
      }
    }
    if (stop !== null) {
      const mark = el('span', 'gauge-stop');
      mark.style.left = `${stop}%`;
      mark.dataset.tip = `Agents stop routing here at ${Math.round(stop)}%`;
      bar.append(mark);
    }
    return bar;
  };

  // D97 item 2: output tokens per minute over the last 15 minutes, beside "at this rate".
  // 0 reads "idle"; a provider whose rate is published as unknown reads "not measured"; no published rate draws nothing.
  const speedNode = output15m => {
    if (output15m === undefined) return null;
    const node = el('span', 'g-now');
    node.dataset.fcNow = '';
    if (output15m === null) {
      node.dataset.nowState = 'not-measured';
      node.append(document.createTextNode('now '), el('b', '', 'not measured'));
    } else if (output15m === 0) {
      node.dataset.nowState = 'idle';
      node.append(el('b', '', 'idle'));
    } else {
      node.append(document.createTextNode('now '), el('b', '', `${countFormat.format(Math.max(1, Math.round(output15m / 15)))} tokens/min`));
    }
    return node;
  };

  const buildForecastLine = (key, forecast, output15m) => {
    const { to, outBefore } = forecast;
    const line = el('div', outBefore ? 'g-sub g-fc is-out' : 'g-sub g-fc');
    line.dataset.fcLine = key;
    const left = el('span');
    const now = speedNode(output15m);
    // One text run after the speed, as the deck draws it, so the line shapes identically.
    const lead = now ? ' \u00b7 ' : '';
    if (now) left.append(now);
    if (outBefore) {
      if (lead) left.append(document.createTextNode(lead));
      const warn = el('span', 'st');
      warn.dataset.fcWarn = '';
      const textSpan = el('span');
      textSpan.append(document.createTextNode('at this rate runs out '), el('b', '', forecast.out));
      warn.append(parseKit(C.sg('warn')), textSpan);
      left.append(warn);
    } else {
      left.append(document.createTextNode(`${lead}at this rate `), el('b', '', `${to}%`), document.createTextNode(' at the reset'));
    }
    line.append(left);
    const right = el('span');
    right.append(document.createTextNode('resets '), el('b', '', forecast.reset));
    if (outBefore && forecast.before) {
      right.append(document.createTextNode(` \u00b7 ${forecast.before} later`));
    }
    line.append(right);
    return line;
  };

  const resetSpan = ms => {
    const s = el('span');
    if (Number.isFinite(ms)) {
      s.append(document.createTextNode('resets '), el('b', '', fmtDowClock(ms)));
    } else {
      s.textContent = 'reset time not reported';
    }
    return s;
  };

  const renderProviderCard = (id, label, p, now, output15m) => {
    const card = el('section', 'gauge-card');
    card.dataset.provider = id;
    const { cur, wExpired, used, resetMs } = currentWeekly(p, now);
    const auxCur = isCurrentAux(p, now);
    const stop = p?.stop_percent ?? p?.forecast?.stop ?? null;
    const fc = projection(used, p?.forecast);

    let badgeMarkup;
    if (used !== null) badgeMarkup = C.st('ok', 'exact');
    else if (!cur && p && (p.stale || p.state === 'stale' || freshnessExpired(p, now))) badgeMarkup = C.st('warn', 'stale');
    else if (p && (p.state === 'error' || p.state === 'invalid')) badgeMarkup = C.st('danger', 'error');
    else badgeMarkup = C.st('neutral', 'unavailable');
    card.append(provHeader(id, label, parseKit(badgeMarkup)));

    const kpi = el('div', 'kpi-val');
    if (used !== null) {
      const rounded = Math.round(used);
      const sessLive = auxCur ? activeWin(p?.session, now) : null;
      const smallText = id === 'codex' && sessLive
        ? `of the week \u00b7 ${Math.round(sessLive.used_percent)}% of the session`
        : `of the week \u00b7 ${Math.max(0, 100 - rounded)}% left`;
      kpi.append(el('span', '', `${rounded}%`), el('small', '', smallText));
    } else {
      const reason = !cur && p ? unavailableReason(p, now)
        : wExpired ? 'weekly window expired' : 'no weekly reading';
      kpi.append(el('span', '', '\u2014'), el('small', '', reason));
    }
    card.append(kpi);

    let ariaLabel;
    if (used !== null && fc) {
      ariaLabel = fc.outBefore
        ? `${Math.round(used)}% used. At this rate it runs out ${fc.out}, before the reset ${fc.reset}`
        : `${Math.round(used)}% used. At this rate ${fc.to}% at the reset ${fc.reset}`;
    } else if (used !== null) {
      ariaLabel = `${label}: ${Math.round(used)}% used`;
    } else {
      ariaLabel = `${label}: unavailable`;
    }
    card.append(buildGaugeBar({ identity: id, used, stop, forecast: fc, key: id, ariaLabel }));

    if (fc) {
      card.append(buildForecastLine(id, fc, output15m));
    } else if (used !== null) {
      const sub = el('div', 'g-sub');
      const left = el('span');
      const speed = speedNode(output15m);
      if (speed) left.append(speed);
      if (speed && stop !== null) left.append(document.createTextNode(' \u00b7 '));
      if (stop !== null) left.append(document.createTextNode(`stops at ${Math.round(stop)}%`));
      sub.append(left, resetSpan(resetMs));
      card.append(sub);
    } else if (!cur && p?.weekly && p.weekly.used_percent !== null) {
      const sub = el('div', 'g-sub');
      sub.append(el('span', '', `last recorded (not current): ${Math.round(p.weekly.used_percent)}%`), resetSpan(resetMs));
      card.append(sub);
    }

    if (id === 'claude') {
      const fableLive = auxCur ? activeWin(p?.fable_weekly, now) : null;
      if (fableLive) {
        const row = el('div', 'g-sub');
        const left = el('span');
        left.append(document.createTextNode('Fable weekly '), el('b', '', `${Math.round(fableLive.used_percent)}%`));
        row.append(left);
        card.append(row);
      }
    } else if (id === 'codex') {
      const sessLive = auxCur ? activeWin(p?.session, now) : null;
      if (sessLive && Number.isFinite(sessLive.resets_at)) {
        const row = el('div', 'g-sub');
        const left = el('span');
        left.append(document.createTextNode('session resets '), el('b', '', fmtClock(sessLive.resets_at)));
        const right = el('span');
        right.append(document.createTextNode('in '), el('b', '', fmtDur(sessLive.resets_at - now)));
        row.append(left, right);
        card.append(row);
      }
      if (auxCur && p?.reset_credits && p.reset_credits.available_count !== null) {
        const rc = p.reset_credits;
        const row = el('div', 'g-sub');
        const left = el('span');
        left.append(document.createTextNode('reset credits '), el('b', '', `${rc.available_count} available`));
        row.append(left);
        card.append(row);
      }
    }
    return card;
  };

  const activePoolHold = (pool, now) => {
    if (!pool) return null;
    if (Array.isArray(pool.holds)) {
      for (const hold of pool.holds) {
        if (Number.isFinite(hold.until) && Number.isFinite(now) && hold.until <= now) continue;
        return { state: hold.state, reason: hold.reason, until: hold.until, structured: true };
      }
      return null;
    }
    if (pool.paused) return { state: 'paused', reason: null, until: NaN, structured: false };
    if (pool.soft_drained) return { state: 'soft_drained', reason: null, until: NaN, structured: false };
    return null;
  };

  const buildPoolHoldRow = (poolId, hold, now) => {
    const row = el('div', 'g-sub');
    row.dataset.poolHold = poolId;
    const left = el('span');
    const verb = hold.state === 'soft_drained' ? 'Draining' : 'Paused';
    left.append(el('b', '', verb));
    if (hold.reason) left.append(document.createTextNode(`: ${hold.reason}`));
    if (Number.isFinite(hold.until)) {
      left.append(
        document.createTextNode(' \u00b7 until '),
        el('b', '', fmtAhead(hold.until, now)),
        document.createTextNode(`, in ${fmtDur(hold.until - now)}.`),
      );
    } else {
      left.append(document.createTextNode(' \u00b7 until cleared.'));
    }
    row.append(left);
    return row;
  };

  const poolStateNode = (pool, now, parentCur, hold) => {
    const mutedSt = (glyph, word) => {
      const s = el('span', 'st');
      s.append(parseKit(C.sg(glyph)), el('span', '', word));
      return s;
    };
    if (hold?.state === 'paused') return parseKit(C.st('neutral', 'paused'));
    if (hold?.state === 'soft_drained') return mutedSt('warn', 'draining');
    const cur = parentCur && isCurrent(pool, now);
    if (!cur) return pool.stale ? mutedSt('warn', 'stale') : parseKit(C.st('neutral', 'unavailable'));
    const w = activeWin(pool.weekly, now);
    if (!w) return parseKit(C.st('neutral', 'unavailable'));
    if (w.used_percent >= 100) return parseKit(C.st('danger', 'exhausted'));
    const s = activeWin(pool.session, now);
    if (pool.session && !s) return mutedSt('warn', 'session unknown');
    if (s && s.used_percent >= 100) return parseKit(C.st('danger', 'session exhausted'));
    return parseKit(C.st('ok', 'routable'));
  };

  const renderAntigravityCard = (p, now, output15m) => {
    const card = el('section', 'gauge-card');
    card.dataset.provider = 'antigravity';
    const parentCur = isCurrent(p, now);
    card.dataset.gaugeProvider = 'antigravity';
    card.append(provHeader('antigravity', 'Antigravity', el('span', 't-m', '2 pools')));

    const pools = p?.pools || {
      'agy-gemini': validatePool('agy-gemini', null),
      'agy-claude': validatePool('agy-claude', null),
    };
    for (const poolId of AGY_POOLS) {
      const pool = pools[poolId] || validatePool(poolId, null);
      const hold = activePoolHold(pool, now);
      const poolCur = parentCur && isCurrent(pool, now);
      const wLive = poolCur ? activeWin(pool.weekly, now) : null;
      const used = wLive ? wLive.used_percent : null;
      const fc = projection(used, pool.forecast);

      const head = el('div', 'g-sub');
      head.dataset.pool = poolId;
      const left = el('span');
      left.append(el('code', '', poolId), document.createTextNode(' '), el('b', '', used !== null ? `${Math.round(used)}%` : '\u2014'));
      head.append(left, poolStateNode(pool, now, parentCur, hold));
      card.append(head);
      if (hold && hold.structured) {
        card.append(buildPoolHoldRow(poolId, hold, now));
      }

      let ariaLabel;
      if (used !== null && fc) {
        ariaLabel = fc.outBefore
          ? `${poolId}: ${Math.round(used)}% used. At this rate it runs out ${fc.out}, before the reset ${fc.reset}`
          : `${poolId}: ${Math.round(used)}% used. At this rate ${fc.to}% at the reset ${fc.reset}`;
      } else if (used !== null) {
        ariaLabel = `${poolId}: ${Math.round(used)}% used`;
      } else {
        ariaLabel = `${poolId}: unavailable`;
      }
      card.append(buildGaugeBar({ identity: 'antigravity', used, stop: null, forecast: fc, key: poolId, ariaLabel }));

      if (fc) {
        card.append(buildForecastLine(poolId, fc));
      } else {
        const sub = el('div', 'g-sub');
        const sLive = parentCur && isCurrentAux(pool, now) ? activeWin(pool.session, now) : null;
        const leftNote = el('span');
        if (sLive) {
          leftNote.append(document.createTextNode('5h session '), el('b', '', `${Math.round(sLive.used_percent)}%`));
        } else if (!poolCur && pool.weekly && pool.weekly.used_percent !== null) {
          leftNote.textContent = `historical only: ${Math.round(pool.weekly.used_percent)}%`;
        } else if (!poolCur) {
          leftNote.textContent = unavailableReason(pool, now);
        } else {
          leftNote.textContent = pool.group || (pool.source === 'agy-usage' ? 'agy usage' : 'Orca');
        }
        const resetMs = Number.isFinite(wLive?.resets_at) ? wLive.resets_at : pool.weekly?.resets_at;
        const rightNote = (poolCur && pool.code === 'window_not_started' && !Number.isFinite(resetMs))
          ? el('span', '', 'window not started')
          : resetSpan(resetMs);
        sub.append(leftNote, rightNote);
        card.append(sub);
      }
    }
    // #865 publishes one Antigravity rate, not one per pool: it is drawn once, under both pools (v3.2.10 item 8).
    const speed = speedNode(output15m);
    if (speed) {
      const rateRow = el('div', 'g-sub');
      rateRow.dataset.fcProviderNow = 'antigravity';
      rateRow.dataset.agyNow = '';
      const left = el('span');
      left.append(speed);
      rateRow.append(left, el('span', 't-m', 'across both pools'));
      card.append(rateRow);
    }
    return card;
  };

  const ESTIMATE_HEADING = '≈ estimates at API list prices';
  const ESTIMATE_LABEL = 'estimate at API list prices';

  // ---- daily chart: Quota % / Tokens / $ ----
  // One day grid for every unit: the switch changes only the unit, never the days or the plot width.
  const USAGE_UNITS = {
    pct: {
      label: 'Quota %', sub: 'percentage points · China time', colHead: 'pp',
      fmt: v => String(v), tipVal: v => `${v} pp`, tick: v => String(v),
    },
    tokens: {
      label: 'Tokens', sub: 'millions of tokens · China time', colHead: 'M tok',
      fmt: v => v.toFixed(1), tipVal: v => `${v.toFixed(1)} M tokens`, tick: v => (Number.isInteger(v) ? String(v) : v.toFixed(1)),
    },
    usd: {
      label: '$', sub: `${ESTIMATE_HEADING} · China time`, colHead: '$ ≈',
      fmt: v => (v >= 1 || v === 0 ? String(Math.round(v)) : v.toFixed(2)),
      tipVal: v => `≈ ${usdExact(v)}`,
      tick: v => (Number.isInteger(v) ? String(v) : v.toFixed(2)),
    },
  };
  // The chosen unit rides on this page's own history entry, beside any state the site router keeps there (#884).
  const UNIT_STATE = 'ceUsageUnit';
  const DAY_MONTH_FMT = new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'short', timeZone: 'Asia/Shanghai' });
  const DAY_KEY_FMT = new Intl.DateTimeFormat('en-CA', { year: 'numeric', month: '2-digit', day: '2-digit', timeZone: 'Asia/Shanghai' });
  const CHINA_OFFSET_MS = 8 * 3600e3;
  const DAILY_SERIES = [
    { key: 'claude', name: 'Claude', identity: 'claude' },
    { key: 'codex', name: 'Codex', identity: 'codex' },
    { key: 'agy', name: 'Antigravity', identity: 'antigravity' },
  ];
  // The quota series that stands for each token provider in the numbers table.
  const QUOTA_TOKEN_KEY = { claude: 'claude', codex: 'codex', antigravity: 'agy' };
  let usageUnit = null;
  const readUnit = () => {
    if (usageUnit) return usageUnit;
    try {
      const stored = window.history.state?.[UNIT_STATE];
      if (typeof stored === 'string' && Object.hasOwn(USAGE_UNITS, stored)) usageUnit = stored;
    } catch { /* history state unavailable: keep the default */ }
    return usageUnit || 'pct';
  };
  const storeUnit = unit => {
    usageUnit = unit;
    try {
      const state = window.history.state;
      const kept = state && typeof state === 'object' ? state : {};
      window.history.replaceState({ ...kept, [UNIT_STATE]: unit }, '');
    } catch { /* history state unavailable: the in-memory choice stays */ }
  };

  const niceStep = raw => {
    if (!(raw > 0)) return 1;
    const mag = 10 ** Math.floor(Math.log10(raw));
    for (const m of [1, 2, 4, 5, 6, 8, 10]) if (m * mag >= raw * (1 - 1e-9)) return m * mag;
    return 10 * mag;
  };
  const chartTicks = (top, unit) => {
    const step = unit === 'pct' ? Math.max(1, niceStep(top / 4)) : niceStep(top / 4);
    return [0, 1, 2, 3, 4].map(k => +(k * step).toFixed(6));
  };
  // Today's projection at the measured pace: the day so far, scaled to the whole China day. #865 publishes no
  // per-day forecast, so every cap says how it was derived.
  const PROJECTED_NOTE = '(projected from today\u2019s elapsed China time)';
  const dayElapsed = now => (Number.isFinite(now) ? ((now + CHINA_OFFSET_MS) % 86400e3) / 86400e3 : NaN);
  const todayForecast = (value, frac) => (value > 0 && frac >= 1 / 24 && frac < 1 ? value / frac : null);

  const quotaSeries = days => {
    const hasAgyCombined = days.some(d => d.quota?.antigravity_percent !== null && d.quota?.antigravity_percent !== undefined);
    const has = key => days.some(d => d.quota && d.quota[key] !== null);
    const hasAgySplit = !hasAgyCombined && (has('agy_gemini_percent') || has('agy_claude_percent'));
    const hasAgyClaude = hasAgySplit && has('agy_claude_percent');
    const series = [
      { key: 'claude', name: 'Claude', identity: 'claude', field: 'claude_percent' },
      { key: 'codex', name: 'Codex', identity: 'codex', field: 'codex_percent' },
    ];
    if (hasAgyCombined) {
      series.push({ key: 'antigravity', name: 'Antigravity', identity: 'antigravity', field: 'antigravity_percent' });
    } else if (hasAgyClaude) {
      series.push({ key: 'agy_gemini', name: 'AGY Gemini', identity: 'antigravity', field: 'agy_gemini_percent' });
      series.push({ key: 'agy_claude', name: 'AGY Claude', identity: 'antigravity', field: 'agy_claude_percent' });
    } else if (hasAgySplit) {
      series.push({ key: 'agy_gemini', name: 'Antigravity', identity: 'antigravity', field: 'agy_gemini_percent' });
    }
    return series.map(s => ({
      ...s,
      tokenKey: QUOTA_TOKEN_KEY[s.key] || null,
      values: days.map(d => {
        const v = d.quota ? d.quota[s.field] : null;
        return isNum(v) ? Math.round(v * 10) / 10 : null;
      }),
      partial: days.map(d => Boolean(d.quota && d.quota.partial_pools.includes(s.key))),
    }));
  };

  const buildDailyModel = (usage, now) => {
    const byDate = new Map(usage.daily.map(d => [d.date, d]));
    let days;
    if (usage.per_day.length) {
      days = usage.per_day.map((d, idx, all) => ({
        date: d.date, label: d.label, today: d.today || (d.partial && idx === all.length - 1), quota: d,
        tokens: d.date ? byDate.get(d.date) || null : null,
      }));
    } else if (usage.daily.some(d => DAILY_SERIES.some(s => d.providers[s.key].tokens !== null))) {
      days = usage.daily.slice(-7).map((d, idx, all) => ({
        date: d.date, label: DOW_FMT.format(Date.parse(d.date + 'T12:00:00+08:00')), today: idx === all.length - 1,
        quota: null, tokens: d,
      }));
    } else {
      return null;
    }
    for (const d of days) d.full = d.date ? `${d.label} ${DAY_MONTH_FMT.format(Date.parse(d.date + 'T12:00:00+08:00'))}` : d.label;
    const todayIdx = days.findIndex(d => d.today);
    const todayKey = Number.isFinite(now) ? DAY_KEY_FMT.format(now) : '';
    const frac = todayIdx >= 0 && (!days[todayIdx].date || days[todayIdx].date === todayKey) ? dayElapsed(now) : NaN;
    const withForecast = s => {
      const v = todayIdx >= 0 ? s.values[todayIdx] : null;
      const fc = v === null || s.partial[todayIdx] ? null : todayForecast(v, frac);
      return {
        ...s,
        fc: fc === null ? null : (s.unit === 'pct' ? Math.round(fc * 10) / 10 : fc),
        fcDraw: fc === null ? null : (s.unit === 'pct' ? Math.round(fc) : fc),
      };
    };
    const tokenRows = DAILY_SERIES.map(s => ({
      ...s,
      tokens: days.map(d => d.tokens?.providers[s.key].tokens ?? null),
      usd: days.map(d => d.tokens?.providers[s.key].usd ?? null),
      cache: days.map(d => d.tokens?.providers[s.key].cache ?? null),
      dayPartial: days.map(d => Boolean(d.tokens?.providers[s.key].partial)),
    })).filter(s => s.tokens.some(v => v !== null));
    const series = {
      pct: quotaSeries(days).map(s => withForecast({ ...s, unit: 'pct' })),
      tokens: tokenRows.map(s => withForecast({
        key: s.key, name: s.name, identity: s.identity, tokenKey: s.key, unit: 'tokens',
        values: s.tokens.map(v => (v === null ? null : v / 1e6)), partial: s.dayPartial.map((p, i) => p && i !== todayIdx),
      })),
      usd: tokenRows.map(s => withForecast({
        key: s.key, name: s.name, identity: s.identity, tokenKey: s.key, unit: 'usd',
        values: s.usd, partial: s.dayPartial.map((p, i) => p && i !== todayIdx),
      })).filter(s => s.values.some(v => v !== null)),
    };
    if (!Object.values(series).some(list => list.some(s => s.values.some(v => v !== null)))) return null;
    const dayTime = Number.isFinite(frac) ? CLOCK_FMT.format(now) : '';
    const legendSource = series.pct.some(s => s.values.some(v => v !== null)) ? series.pct : series.tokens;
    return { days, todayIdx, dayTime, series, tokenRows, legend: legendSource.map(({ name, identity }) => ({ name, identity })) };
  };

  const cacheShade = v => (v < 73 ? 1 : v < 80 ? 2 : v < 86 ? 3 : v < 90 ? 4 : 5);
  const gridTemplate = n => `var(--g) repeat(${n}, minmax(0, 1fr))`;

  const chartColumn = (model, unit, list, idx) => {
    const U = USAGE_UNITS[unit];
    const day = model.days[idx];
    const quotaDay = unit === 'pct' ? day.quota : null;
    const col = el('div', `fbar-col uch-col${day.today ? ' is-today' : ''}`);
    col.setAttribute('role', 'img');
    col.tabIndex = 0;
    const group = el('div', 'fbar-group');
    const tipParts = [];
    for (const s of list) {
      const v = s.values[idx];
      const one = el('div', 'fbar-one');
      if (v === null) {
        if (unit !== 'pct') {
          tipParts.push(`${s.name} not measured`);
          continue;
        }
        tipParts.push(`${s.name} unavailable (gap, not zero)`);
        one.dataset.interval = 'unavailable';
        const seg = el('div', 'fbar-seg');
        seg.dataset.identity = s.identity;
        seg.style.height = '0%';
        one.append(el('span', 'fbar-val', '—'), seg);
        group.append(one);
        continue;
      }
      const partial = s.partial[idx];
      const spanText = partial && quotaDay ? formatGapSpans(quotaDay.gap_spans[s.key]) : '';
      const partialNote = partial && unit === 'pct' ? ` (partial: no readings${spanText ? ' ' + spanText : ''})` : partial ? ' (partial reading)' : '';
      const fc = day.today ? s.fc : null;
      const fcDraw = day.today ? s.fcDraw : null;
      const cap = fc !== null && fc > v ? fc - v : 0;
      const capDraw = fcDraw !== null && fcDraw > v ? fcDraw - v : 0;
      tipParts.push(cap > 0
        ? `${s.name} ${U.tipVal(v)} so far, ${U.tipVal(fc)} forecast ${PROJECTED_NOTE}${partialNote}`
        : `${s.name} ${U.tipVal(v)}${partialNote}`);
      if (v === 0) one.dataset.interval = 'zero';
      if (partial) one.dataset.partial = '1';
      one.append(el('span', 'fbar-val', U.fmt(v)));
      if (capDraw > 0) {
        const capEl = el('div', 'fbar-cap');
        capEl.dataset.identity = s.identity;
        capEl.dataset.tip = `${s.name} today: ${U.tipVal(v)} so far · ${U.tipVal(fc)} forecast ${PROJECTED_NOTE}`;
        capEl.style.height = `${+(capDraw / model.top * 100).toFixed(2)}%`;
        one.append(capEl);
      }
      const seg = el('div', 'fbar-seg');
      seg.dataset.identity = s.identity;
      seg.style.height = `${+(v / model.top * 100).toFixed(2)}%`;
      one.append(seg);
      group.append(one);
    }
    if (quotaDay?.window_reset) tipParts.push('window reset (no cross-reset delta)');
    if (quotaDay?.midnight_gap) tipParts.push('overnight step omitted');
    if (quotaDay?.negative_step) tipParts.push('negative step omitted as ambiguous');
    if (quotaDay?.reset_ambiguity) tipParts.push('reset ambiguity omitted');
    const tip = `${day.full}${day.today ? ' (today)' : ''}: ${tipParts.join(' · ')}`;
    col.setAttribute('aria-label', tip);
    col.dataset.tip = tip;
    col.append(group);
    return col;
  };

  // Antigravity gets a cache row only once one of its days has a measured cache hit (v3.2.10 draws Claude and Codex);
  // Codex keeps its hatched "not measured" row.
  const cacheSeries = model => model.tokenRows.filter(s => s.key !== 'agy' || s.cache.some(v => v !== null));

  const cacheRows = model => {
    const wrap = el('div', 'uch-cache');
    wrap.dataset.usageCache = '';
    wrap.setAttribute('aria-label', 'Daily cache hit');
    for (const s of cacheSeries(model)) {
      const row = el('div', 'uch-c-row');
      row.dataset.cacheProvider = s.key;
      row.style.gridTemplateColumns = gridTemplate(model.days.length);
      const lbl = el('span', 'uch-c-lbl');
      lbl.dataset.identity = s.identity;
      lbl.append(parseKit(C.provIc(s.identity)), el('span', '', `${s.name} cache`));
      row.append(lbl);
      model.days.forEach((d, i) => {
        const ratio = s.cache[i];
        const v = ratio === null ? null : Math.round(ratio * 100);
        const cell = el('div', `uch-c-cell${v === null ? ' is-none' : ''}`);
        const tip = v === null ? `${s.name} ${d.full}: cache hit not measured` : `${s.name} ${d.full}: ${v}% cache hit`;
        cell.setAttribute('role', 'img');
        cell.tabIndex = 0;
        cell.dataset.identity = s.identity;
        if (v !== null) cell.dataset.cacheShade = String(cacheShade(v));
        cell.setAttribute('aria-label', tip);
        cell.dataset.tip = tip;
        row.append(cell);
      });
      wrap.append(row);
    }
    return wrap;
  };

  const numbersTable = (model, unit, open) => {
    const U = USAGE_UNITS[unit];
    const det = el('details', 'disc uch-nums');
    if (open) det.open = true;
    const sum = el('summary');
    sum.append(el('span', '', 'Show numbers'));
    const wrap = el('div', 'tbl-wrap t-scroll');
    wrap.tabIndex = 0;
    wrap.setAttribute('role', 'region');
    wrap.setAttribute('aria-label', 'Usage per day numbers');
    const table = el('table', 'uch-tbl');
    table.append(el('caption', 'vh', `Usage per day, last ${model.days.length} days (${U.label})`));
    const head = el('tr');
    head.append(el('th', '', 'Day'), el('th', '', 'Provider'));
    for (const [key, label] of [['pct', 'Quota %'], ['tokens', 'Tokens'], ['usd', '$ ≈']]) {
      head.append(el('th', `num${unit === key ? ' is-unit' : ''}`, label));
    }
    head.append(el('th', 'num', 'Cache hit'));
    for (const th of head.children) th.scope = 'col';
    const thead = el('thead');
    thead.append(head);
    const tokenByKey = new Map(model.tokenRows.map(s => [s.key, s]));
    const pctRows = model.series.pct.map(s => ({ name: s.name, identity: s.identity, pct: s, token: s.tokenKey && !model.series.pct.some(o => o !== s && o.tokenKey === s.tokenKey) ? tokenByKey.get(s.tokenKey) : null }));
    const covered = new Set(pctRows.filter(r => r.token).map(r => r.token.key));
    const rows = [...pctRows, ...model.tokenRows.filter(s => !covered.has(s.key)).map(s => ({ name: s.name, identity: s.identity, pct: null, token: s }))];
    const tbody = el('tbody');
    const fcFor = (key, tokenKey) => model.series[key].find(s => s.tokenKey === tokenKey)?.fc ?? null;
    model.days.forEach((d, i) => {
      rows.forEach((r, ri) => {
        const tr = el('tr', d.today ? 'is-today' : '');
        const th = el('th', '', ri === 0 ? d.full : '');
        th.scope = 'row';
        const who = el('td');
        const rh = el('span', 'rh');
        rh.dataset.identity = r.identity;
        rh.append(parseKit(C.provIc(r.identity)), el('span', 'rh-n', r.name));
        who.append(rh);
        const pv = r.pct ? r.pct.values[i] : null;
        const pctCell = el('td', `num${unit === 'pct' ? ' is-unit' : ''}`,
          pv === null ? '—' : d.today && r.pct.fc > pv ? `${pv} pp (projected ${r.pct.fc})` : `${pv} pp`);
        if (r.pct) {
          if (pv === null) pctCell.dataset.interval = 'unavailable';
          else if (pv === 0) pctCell.dataset.interval = 'zero';
          if (pv !== null && r.pct.partial[i]) pctCell.dataset.partial = '1';
        }
        const tv = r.token ? r.token.tokens[i] : null;
        const tfc = r.token ? fcFor('tokens', r.token.key) : null;
        const tM = tv === null ? null : tv / 1e6;
        const uv = r.token ? r.token.usd[i] : null;
        const ufc = r.token ? fcFor('usd', r.token.key) : null;
        const cv = r.token ? r.token.cache[i] : null;
        const dollars = el('td', `num${unit === 'usd' ? ' is-unit' : ''}`);
        dollars.append(uv === null ? 'not measured' : estimatedAmount('span', '', uv));
        if (uv !== null && d.today && ufc > uv) {
          dollars.append(' (projected ', estimatedAmount('span', '', ufc), ')');
        }
        tr.append(
          th, who, pctCell,
          el('td', `num${unit === 'tokens' ? ' is-unit' : ''}`, tM === null ? 'not measured'
            : d.today && tfc > tM ? `${tM.toFixed(1)} M (projected ${tfc.toFixed(1)} M)` : `${tM.toFixed(1)} M`),
          dollars,
          el('td', 'num', !r.token ? '—' : cv === null ? 'not measured' : `${Math.round(cv * 100)}%`),
        );
        tbody.append(tr);
      });
    });
    table.append(thead, tbody);
    wrap.append(table);
    det.append(sum, wrap);
    return det;
  };

  const chartBodyNodes = (model, unit, tableOpen) => {
    const U = USAGE_UNITS[unit];
    const list = model.series[unit];
    const vals = list.flatMap(s => [...s.values, s.fc, s.fcDraw]).filter(v => v !== null);
    if (!list.some(s => s.values.some(v => v !== null))) {
      const note = el('p', 'kpi-sub', model.emptyNote?.[unit] || '');
      note.dataset.usageUnitEmpty = unit;
      return [note, ...(cacheSeries(model).length ? [cacheRows(model)] : []), numbersTable(model, unit, tableOpen)];
    }
    model.top = chartTicks(Math.max(unit === 'pct' ? 1 : 0, ...vals), unit)[4];
    const ticks = chartTicks(Math.max(unit === 'pct' ? 1 : 0, ...vals), unit);
    const n = model.days.length;
    const plot = el('div', 'fchart-plot');
    plot.setAttribute('role', 'group');
    plot.setAttribute('aria-label', `Usage per day, ${U.label}`);
    plot.style.gridTemplateColumns = gridTemplate(n);
    const fy = el('div', 'fy');
    fy.setAttribute('aria-hidden', 'true');
    for (const t of ticks) {
      const tick = el('span', '', U.tick(t));
      tick.style.bottom = `${+(t / model.top * 100).toFixed(2)}%`;
      fy.append(tick);
    }
    const grid = el('div', 'fgrid');
    grid.setAttribute('aria-hidden', 'true');
    for (const t of ticks.slice(1)) {
      const line = el('i');
      line.style.bottom = `${+(t / model.top * 100).toFixed(2)}%`;
      grid.append(line);
    }
    plot.append(fy, grid, ...model.days.map((_, i) => chartColumn(model, unit, list, i)));
    const axis = el('div', 'uch-axis');
    axis.setAttribute('aria-hidden', 'true');
    axis.style.gridTemplateColumns = gridTemplate(n);
    axis.append(el('span', '', U.colHead), ...model.days.map(d => el('span', d.today ? 'is-today' : '', d.label)));
    const nodes = [plot, axis];
    if (cacheSeries(model).length) nodes.push(cacheRows(model));
    const t = model.todayIdx;
    if (t >= 0 && model.dayTime && list.some(s => s.fcDraw !== null && s.values[t] !== null && s.fcDraw > s.values[t])) {
      const pace = el('p', 'kit-note uch-note', `The lighter cap on today\u2019s bar is projected from today\u2019s pace (so far \u00f7 the elapsed China day, ${model.dayTime}).`);
      pace.dataset.usagePaceNote = '';
      nodes.push(pace);
    }
    nodes.push(numbersTable(model, unit, tableOpen));
    return nodes;
  };

  const formatGapSpans = spans => (Array.isArray(spans)
    ? spans.map(([a, b]) => `${fmtDowClock(a)} – ${fmtDowClock(b)}`).join(', ')
    : '');

  const renderDailyChart = (model, busy, panel) => {
    const unit = readUnit();
    const chart = el('div', 'fchart uch-chart');
    chart.dataset.fluidChart = 'usage7d';
    chart.dataset.usageActive = unit;
    chart.style.setProperty('--gut', '112px');
    chart.style.setProperty('--gut-n', '30px');
    if (busy) {
      chart.setAttribute('aria-busy', 'true');
      const bar = el('div', 'chart-busy-bar');
      const left = el('span');
      left.append(parseKit(C.sg('working')), document.createTextNode(` ${busy}`));
      bar.append(left, el('span', '', 'old data stays visible'));
      chart.append(bar);
    }
    const top = el('div', 'uch-bar');
    const sw = el('div', 'seg');
    sw.setAttribute('role', 'radiogroup');
    sw.setAttribute('aria-label', 'Usage chart unit');
    sw.dataset.usageUnit = '';
    const legend = el('div', 'fchart-legend');
    for (const item of model.legend) {
      const leg = el('span', 'fchart-leg-i');
      leg.dataset.identity = item.identity;
      leg.append(parseKit(C.provIc(item.identity)), el('span', '', item.name));
      legend.append(leg);
    }
    if (model.series.pct.some(s => s.partial.some(Boolean))) {
      const item = el('span', 'fchart-leg-i');
      item.dataset.usagePartialLegend = '1';
      item.append(el('i', 'usage-part-sw'), el('span', '', 'dashed edge: some hours unread'));
      legend.append(item);
    }
    const body = el('div', 'uch-body');
    body.dataset.usageBody = '';
    body.append(...chartBodyNodes(model, unit, false));
    for (const [key, U] of Object.entries(USAGE_UNITS)) {
      const btn = el('button');
      const check = el('i', 'ck', '\u2713');
      check.setAttribute('aria-hidden', 'true');
      btn.append(check, document.createTextNode(U.label));
      btn.type = 'button';
      btn.setAttribute('role', 'radio');
      btn.setAttribute('aria-checked', String(key === unit));
      btn.dataset.unit = key;
      btn.addEventListener('click', () => {
        if (chart.dataset.usageActive === key) return;
        for (const b of sw.querySelectorAll('[role="radio"]')) b.setAttribute('aria-checked', String(b === btn));
        chart.dataset.usageActive = key;
        storeUnit(key);
        const sub = panel.querySelector('[data-usage-unit-sub]');
        if (sub) sub.textContent = U.sub;
        const wasOpen = body.querySelector('.uch-nums')?.open === true;
        body.replaceChildren(...chartBodyNodes(model, key, wasOpen));
      });
      sw.append(btn);
    }
    top.append(sw, legend);
    chart.append(top, body);
    return chart;
  };

  const cacheSummary = (model, tokenUsage) => {
    if (!model || !tokenUsage) return '';
    return model.tokenRows.map(s => {
      const ratio = tokenUsage.providers.find(p => p.provider === s.key)?.cacheWeek ?? null;
      // Antigravity is named only with a measured week; Claude and Codex always say which they are.
      if (ratio === null && s.key === 'agy') return '';
      return ratio === null ? `${s.name} not measured` : `${s.name} ${Math.round(ratio * 100)}% cache hit`;
    }).filter(Boolean).join(' · ');
  };

  const TOKENS_EMPTY_NOTE = 'No token counts were read for these days.';
  const historyNote = usage => {
    if (usage.history.stale) return 'Daily quota history is stale (recorded samples fall outside the current 7-day China window).';
    if (!usage.history.available && usage.history.code === 'invalid') return 'Daily quota history is unavailable (corrupt or unreadable history file).';
    if (usage.per_day.length) {
      const n = usage.history.sample_count || usage.per_day.length;
      return `Hourly snapshots recorded (${n} ${n === 1 ? 'sample' : 'samples'}), waiting for at least two readings in the same reset window before drawing daily deltas.`;
    }
    return 'No daily quota history yet; this chart fills in as bounded China-local hourly snapshots accumulate.';
  };

  const renderChartPanel = (usage, busy = '', now = Date.now()) => {
    const panel = el('section', 'panel');
    panel.dataset.usageChart = '1';
    panel.dataset.usageChartPanel = '';
    panel.setAttribute('aria-label', 'Quota used per day');

    const model = buildDailyModel(usage, now);
    const hd = el('div', 'panel-hd');
    const hdL = el('span', 'hd-l');
    const sub = el('span', 'hd-n', model ? USAGE_UNITS[readUnit()].sub : USAGE_UNITS.pct.sub);
    sub.dataset.usageUnitSub = '';
    hdL.append(document.createTextNode('Quota used per day '), sub);
    const summaryText = cacheSummary(model, usage.tokenUsage);
    const hdR = el('span', 'hd-r');
    const summarySpan = el('span', '', summaryText);
    summarySpan.dataset.usageSummary = '';
    hdR.append(summarySpan);
    hd.append(hdL, hdR);
    panel.append(hd);

    const body = el('div', 'panel-body');
    if (model) {
      model.emptyNote = { pct: historyNote(usage), tokens: TOKENS_EMPTY_NOTE, usd: TOKENS_EMPTY_NOTE };
      body.append(renderDailyChart(model, busy, panel));
    } else {
      body.append(el('p', 'kpi-sub', historyNote(usage)));
    }
    if (usage.gaps.length) {
      const note = el('p', 'kpi-sub', usage.gaps.join(' · '));
      note.dataset.usageGaps = '1';
      body.append(note);
    }
    panel.append(body);
    return panel;
  };

  const countFormat = new Intl.NumberFormat('en-US');
  const twoDecimals = new Intl.NumberFormat('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  // Whole dollars stay whole ($14); other amounts keep cents ($11.40), as the v3.2.8 rows draw them.
  const usdExact = value => {
    if (value === null) return '—';
    if (value > 0 && value < .01) return '<$0.01';
    return Number.isInteger(value) ? `$${countFormat.format(value)}` : `$${twoDecimals.format(value)}`;
  };
  const estimatedAmount = (tag, cls, value) => {
    const amount = el(tag, cls);
    if (value !== null) {
      const mark = el('span', 'est-mark', '≈');
      mark.setAttribute('role', 'img');
      mark.setAttribute('aria-label', ESTIMATE_LABEL);
      mark.dataset.tip = ESTIMATE_LABEL;
      amount.append(mark, ' ');
    }
    amount.append(usdExact(value));
    return amount;
  };
  const compactTokens = value => {
    if (value >= 1e6) return `${+(value / 1e6).toFixed(2)} M`;
    if (value >= 1e3) return `${+(value / 1e3).toFixed(2)} k`;
    return countFormat.format(value);
  };
  const panelHeading = (panel, title, aside) => {
    panel.setAttribute('aria-label', title);
    const heading = el('div', 'panel-hd');
    heading.append(el('span', 'hd-l', title), el('span', 'hd-r', aside));
    panel.append(heading);
  };

  const apiValuePanel = usage => {
    const panel = el('section', 'panel');
    panel.dataset.apiValue = '';
    panelHeading(panel, 'The same work at API prices', `${ESTIMATE_HEADING} · as of ${usage.pricesAsOf}`);
    const body = el('div', 'panel-body');
    const kpi = el('div', 'kpi-val');
    const omittedReason = usage.unattributed > 0
      ? (usage.unattributed === usage.leftOut ? 'insufficient request detail' : 'no list price or insufficient request detail')
      : 'no list price';
    const unpriced = usage.leftOut > 0 ? ` · ${compactTokens(usage.leftOut)} tokens left out: ${omittedReason}` : '';
    const period = usage.partial ? 'partial week' : 'this week';
    kpi.append(estimatedAmount('span', '', usage.total), el('small', '', period + unpriced));
    body.append(kpi);
    for (const { provider, tokens, usd: value, unpriced, partial, models } of usage.providers) {
      const meta = TOKEN_PROVIDERS[provider];
      // D97 item 3: a measured provider opens into its models (share of its $ estimate, mini bar, amount);
      // unpriced models stay listed inside it with the reason they carry no amount.
      const disclose = models.length > 0 || unpriced.length > 0;
      const row = disclose ? el('summary') : el('div', 'api-row');
      row.append(provHeader(meta.identity, meta.label).firstElementChild);
      if (value === null) {
        row.append(el('span', 'api-amt is-none', tokens === null ? 'not measured' : 'no amount available'));
      } else {
        const estimate = el('span', 'api-amt');
        estimate.append(estimatedAmount('b', '', value));
        row.append(estimate);
        if (partial) row.append(parseKit(C.st('info', 'partial reading')));
      }
      if (tokens === null) row.append(parseKit(C.st('neutral', partial ? 'reading incomplete' : 'no token records')));
      else {
        const measured = `${countFormat.format(tokens)} tokens measured`;
        row.dataset.tip = measured;
        row.setAttribute('aria-description', measured);
      }
      const cacheNote = provider === 'agy' && usage.agyCacheWriteUnsplit
        ? el('p', 'api-prov-note', 'Cache writes are not split out by Antigravity; counted at standard input rates.')
        : null;
      if (cacheNote) cacheNote.dataset.apiProvNote = '';
      if (!disclose) {
        row.dataset.apiProvider = provider;
        body.append(row, ...(cacheNote ? [cacheNote] : []));
        continue;
      }
      const details = el('details', 'disc api-prov');
      details.open = true;
      details.dataset.apiProvider = provider;
      const list = el('div', 'api-models');
      list.dataset.identity = meta.identity;
      for (const model of models) {
        const share = value > 0 ? Math.max(0, Math.min(100, Math.round(model.usd / value * 100))) : 0;
        const line = el('div', 'api-m-row');
        line.dataset.apiModel = model.model;
        const bar = el('span', 'api-m-b');
        const track = el('span', 'pj-t');
        const fill = el('i');
        fill.style.width = `${share}%`;
        track.append(fill);
        bar.append(track, el('span', 'pj-p', `${share}%`));
        line.append(el('code', 'api-m-n', model.model), bar, estimatedAmount('span', 'api-m-usd', model.usd));
        list.append(line);
      }
      for (const model of unpriced) {
        const line = el('div', 'api-m-row is-unpriced');
        line.dataset.apiModel = model.model;
        const reason = model.attributionMissing ? 'insufficient request detail' : 'no list price';
        line.append(el('code', 'api-m-n', model.model), el('span', 'api-amt is-none', reason),
          el('span', 'api-m-usd t-m', `${compactTokens(model.tokens)} tokens counted`));
        list.append(line);
      }
      if (cacheNote) list.append(cacheNote);
      details.append(row, list);
      body.append(details);
    }
    const basisNote = el('p', 'kit-note',
      'Estimates use measured tokens and pinned API list prices; they are not billing totals.');
    basisNote.id = 'usage-api-estimate-basis';
    body.append(basisNote);
    panel.append(body);
    return panel;
  };

  // D97 item 4: up to ten named task worktrees, each scaled to the costliest, linking to its Task page.
  const worktreesPanel = usage => {
    const rows = usage.topWorktrees;
    const panel = el('section', 'panel');
    panel.dataset.topWorktrees = '';
    const costliest = Math.max(0, ...rows.map(row => row.usd));
    const count = usage.taskCount;
    const period = usage.partial || usage.tasksPartial ? 'read' : 'this week';
    panelHeading(panel, 'Biggest task worktrees', count === null ? '' : `${count} ${count === 1 ? 'task' : 'tasks'} ${period} · `);
    const summary = panel.querySelector('.hd-r');
    summary.dataset.wtSummary = '';
    if (usage.medianUsd !== null) {
      summary.append('typical ', ...estimatedAmount('span', '', usage.medianUsd).childNodes, ' · ');
    }
    summary.append('costliest ', ...estimatedAmount('span', '', costliest).childNodes, ` · ${ESTIMATE_HEADING}`);
    summary.normalize();
    const list = el('div', 'wt-cost-list');
    for (const task of rows) {
      const repo = /^([a-z0-9][a-z0-9_.-]{0,55})\//.exec(task.name)?.[1];
      const slug = task.issue && task.issue <= 9_999_999 && repo ? `${repo}.${task.issue}` : '';
      const row = el(slug ? 'a' : 'div', 'data-row wt-cost-row');
      row.dataset.wtRow = task.issue ? String(task.issue) : task.name;
      row.dataset.worktree = task.name;
      if (slug) row.setAttribute('href', `/steps/${slug}`);
      const name = el('span', 'wt-cost-n');
      if (task.issue) name.append(parseKit(C.iss(`#${task.issue} (${task.title || 'Title unavailable'})`)));
      else if (task.issues.length > 1) {
        name.textContent = task.issues.map(n => `#${n}`).join(', ');
        name.dataset.tip = task.name;
      } else name.append(el('code', '', task.name));
      const bar = el('span', 'wt-cost-bar');
      bar.setAttribute('aria-hidden', 'true');
      const fill = el('i');
      fill.style.width = `${costliest > 0 ? (task.usd / costliest * 100).toFixed(1) : 0}%`;
      bar.append(fill);
      const go = el('span', 'wt-cost-go', slug ? '\u203a' : '');
      go.setAttribute('aria-hidden', 'true');
      row.append(name, bar, estimatedAmount('span', 'wt-cost-usd', task.usd), go);
      list.append(row);
    }
    panel.append(list);
    return panel;
  };

  const projectShare = (provider, { tokens, share }) => {
    const meta = TOKEN_PROVIDERS[provider];
    const cell = el('span', 'pj-b');
    cell.dataset.identity = meta.identity;
    cell.dataset.tokenProvider = provider;
    const label = tokens === null ? 'not measured' : `${countFormat.format(tokens)} tokens measured`;
    const description = `${meta.label} · ${label}`;
    cell.dataset.tip = description;
    cell.setAttribute('role', 'img');
    cell.setAttribute('aria-label', description + (share === null ? '' : ` · ${share}%`));
    const track = el('span', 'pj-t');
    if (share !== null) {
      const fill = el('i');
      fill.style.width = `${share}%`;
      track.append(fill);
    }
    cell.append(track, el('span', 'pj-p', share === null ? '—' : `${share}%`));
    return cell;
  };

  const agyAbsentNote = agy => {
    const note = el('div', 'pj-idle', agy?.partial
      ? 'agy: not measured · reading incomplete'
      : 'agy: not measured · no token records');
    note.dataset.agyNotMeasured = '';
    return note;
  };

  const projectRow = project => {
    const row = el('div', 'pj-row');
    row.dataset.rowKind = project.kind;
    if (project.seatKey) row.dataset.seatKey = project.seatKey;
    const name = el('span', 'pj-n');
    name.append(el('span', '', project.name));
    if (project.kind === 'seat') {
      row.classList.add('is-seat');
      name.append(el('span', 'pj-tag', 'seat'));
    }
    if (project.kind === 'unattributed') row.classList.add('is-unattributed');
    row.append(
      name,
      estimatedAmount('span', 'pj-usd', project.usd),
      projectShare('claude', project.claude),
      projectShare('codex', project.codex),
      projectShare('agy', project.agy),
    );
    return row;
  };

  const byProjectPanel = usage => {
    const panel = el('section', 'panel');
    panel.dataset.byProject = '';
    const agy = usage.providers.find(p => p.provider === 'agy');
    const agyAbsent = !agy || agy.tokens === null;
    panelHeading(panel, 'By project', `${ESTIMATE_HEADING} · ${usage.partial ? 'share of tokens read' : 'share of the week’s tokens'}`);
    if (!usage.byProject.length) {
      const empty = el('div', 'empty inline');
      empty.dataset.byProjectEmpty = '';
      const reason = usage.partial ? 'Session records could only be read in part.'
        : 'No session records were read this week, so no project has a share.';
      empty.append(el('span', 'eg', '·'), el('b', '', 'No project readings'), el('span', '', reason));
      panel.append(empty);
      return panel;
    }
    const list = el('div', 'pj-list');
    const headings = el('div', 'pj-row pj-h');
    headings.setAttribute('aria-hidden', 'true');
    headings.append(...['project', '$ ≈', 'Claude', 'Codex', 'Antigravity'].map(label => el('span', '', label)));
    list.append(headings);
    list.append(...usage.byProject.filter(row => row.kind === 'project').map(projectRow));
    if (agyAbsent) list.append(agyAbsentNote(agy));
    if (usage.idle.length) {
      const idle = el('div', 'pj-idle', `${usage.idle.join(' · ')} · no tokens this week`);
      idle.dataset.idleProjects = '';
      list.append(idle);
    }
    const rawSeats = usage.byProject.filter(row => row.kind === 'seat');
    const unattributed = usage.byProject.filter(row => row.kind === 'unattributed');
    const bySeat = new Map(rawSeats.filter(row => row.seatKey).map(row => [row.seatKey, row]));
    const emptyShare = provider => {
      const measured = usage.providers.some(p => p.provider === provider && p.tokens !== null);
      return { tokens: measured ? 0 : null, share: measured ? 0 : null };
    };
    const seats = SEAT_ORDER.map(key => bySeat.get(key) || {
      seatKey: key,
      name: SEAT_NAMES[key],
      usd: null,
      kind: 'seat',
      claude: emptyShare('claude'),
      codex: emptyShare('codex'),
      agy: emptyShare('agy'),
    });
    const divider = el('div', 'pj-sep', 'Seats');
    divider.dataset.seatSep = '';
    list.append(divider, ...seats.map(projectRow), ...unattributed.map(projectRow));
    const note = el('p', 'kit-note pj-note',
      'Workers count toward the seat that dispatched them. Seat rows are not counted in projects.');
    note.dataset.byProjectNote = '';
    list.append(note);
    if (usage.partial) list.append(el('div', 'pj-idle', 'Partial reading · some session records were not read'));
    panel.append(list);
    return panel;
  };

  const tokenPanels = usage => {
    const pair = el('div', 'pair-row api-pair');
    pair.dataset.checkPair = 'usage-api';
    pair.append(apiValuePanel(usage), byProjectPanel(usage));
    return usage.topWorktrees.length ? [pair, worktreesPanel(usage)] : [pair];
  };

  // ---- top bar status ----
  const syncChrome = (root, usage, now, opts = {}) => {
    const claude = usage.providers.find(p => p.provider === 'claude');
    const { used, resetMs } = currentWeekly(claude, now);
    const resetPart = claude?.forecast?.reset || fmtDowClock(resetMs);
    const status = opts.error || (used === null ? 'usage unavailable'
      : `${Math.round(used)}% of the week used${resetPart ? ' · resets ' + resetPart : ''}`);
    site.setStatus(root, {
      subject: 'usage',
      status,
      tone: opts.tone || (opts.error || used === null ? 'warn' : 'ok'),
    });
  };

  const renderSessionEnded = (root, now) => {
    const panel = el('section', 'panel');
    panel.setAttribute('aria-label', 'Session authorization required');
    const hd = el('div', 'panel-hd');
    const hdL = el('span', 'hd-l');
    hdL.append(parseKit(C.sg('danger')), document.createTextNode(' Session authorization required'));
    hd.append(hdL);
    const body = el('div', 'panel-body');
    body.append(el('p', 'kpi-sub', 'This page is no longer authorized (the session ended or the controller restarted). Reload the page to sign in again.'));
    const reloadBtn = el('button', 'btn', 'Reload');
    reloadBtn.type = 'button';
    reloadBtn.addEventListener('click', () => window.location.reload());
    body.append(reloadBtn);
    panel.append(hd, body);
    root.replaceChildren(panel);
    root.removeAttribute('aria-busy');
    delete root.dataset.usageLoaded;
    delete root.dataset.usageUpdating;
    root.dataset.usageAuthDenied = '1';
    syncChrome(root, validateUsage(null), now, {
      error: 'session ended \u00b7 reload to sign in',
      tone: 'danger',
    });
  };

  // ---- main render (never blanks while refreshing) ----
  const render = (root, rawUsage, opts = {}) => {
    const now = Number.isFinite(opts.now) ? opts.now : Date.now();
    const usage = validateUsage(rawUsage);
    const byProv = Object.fromEntries(usage.providers.map(p => [p.provider, p]));
    const speed = provider => usage.tokenUsage?.providers.find(p => p.provider === provider)?.output15m;
    const grid = el('div', 'gauge-grid');
    grid.dataset.usageGauges = '1';
    grid.append(
      renderProviderCard('claude', 'Claude', byProv.claude || null, now, speed('claude')),
      renderProviderCard('codex', 'OpenAI Codex', byProv.codex || null, now, speed('codex')),
      renderAntigravityCard(byProv.antigravity || null, now, speed('agy')),
    );
    const nextNodes = [grid];
    if (grid.querySelector('[data-fc]')) {
      nextNodes.push(el('p', 'fc-note', grid.querySelector('[data-fc-now]') ? FORECAST_SPEED_NOTE : FORECAST_NOTE));
    }
    nextNodes.push(renderChartPanel(usage, opts.busy || '', now));
    if (usage.tokenUsage) nextNodes.push(...tokenPanels(usage.tokenUsage));
    root.replaceChildren(...nextNodes);
    root.removeAttribute('aria-busy');
    root.dataset.usageLoaded = '1';
    delete root.dataset.usageUpdating;
    delete root.dataset.usageAuthDenied;
    syncChrome(root, usage, now, opts);
    return usage;
  };

  // ---- live fetch + refresh without blanking ----
  const readCsrf = () => (document.querySelector('meta[name="ce-csrf"]') || {}).content || '';

  const fetchUsage = async () => {
    const res = await fetch('/api/om?view=usage', {
      method: 'GET',
      credentials: 'same-origin',
      cache: 'no-store',
      redirect: 'error',
      headers: { 'X-CE-CSRF': readCsrf() },
    });
    if (!res.ok) {
      const err = new Error('usage read ' + res.status);
      err.status = res.status;
      throw err;
    }
    const doc = await res.json();
    const build = doc?.tab?.build;
    if (doc?.ok !== true || !build || !Object.hasOwn(build, 'usage')) throw new Error('missing Usage read');
    return build.usage;
  };

  const mount = root => {
    let lastUsage = null;
    let pending = false;
    let authDenied = false;

    const readWithAuthRetry = async () => {
      try {
        return await fetchUsage();
      } catch (err) {
        if (!isDenied(err)) throw err;
        if (document.hidden) {
          const ab = new Error('abandoned');
          ab.abandoned = true;
          throw ab;
        }
        await new Promise(resolve => setTimeout(resolve, AUTH_RETRY_MS));
        if (document.hidden) {
          const ab = new Error('abandoned');
          ab.abandoned = true;
          throw ab;
        }
        return await fetchUsage();
      }
    };

    const refresh = async () => {
      if (pending || authDenied) return;
      pending = true;
      if (lastUsage !== null) {
        // Keep existing panels visible while refreshing (D48 / #745).
        root.dataset.usageUpdating = '1';
      }
      try {
        const raw = await readWithAuthRetry();
        lastUsage = render(root, raw, { now: Date.now() });
      } catch (err) {
        delete root.dataset.usageUpdating;
        if (err?.abandoned) {
          return;
        }
        if (isDenied(err)) {
          authDenied = true;
          lastUsage = null;
          renderSessionEnded(root, Date.now());
        } else if (lastUsage === null) {
          render(root, { ok: false, state: 'error', stale: true, providers: [], per_day: [] }, {
            now: Date.now(),
            error: 'usage read failed',
          });
        } else {
          syncChrome(root, lastUsage, Date.now(), { error: 'refresh failed \u00b7 showing last read' });
        }
      } finally {
        pending = false;
      }
    };

    setInterval(() => {
      if (!document.hidden && !authDenied) refresh();
    }, 30000);
    return refresh();
  };

  site.mount('usage', mount);
})();
