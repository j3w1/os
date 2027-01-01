// Previews page adapter (#792, PES-V local registry read on request, no collector).
// Loaded after classic om-ui.js and om-site.js; registers before DOMContentLoaded via CESite.mount().
// Reads /api/previews on the Workboard cadence while this page is visible.
// All DOM updates go through CESite.nodes() (the single audited sink). Never uses banned HTML sinks.
import { REFRESH_MS } from './om-work-read.js';

(() => {
  'use strict';

  const C = window.CEUI;
  const Site = window.CESite;

  const fmtHM = new Intl.DateTimeFormat('en-GB', { timeZone: 'Asia/Shanghai', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
  const fmtDate = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit' });
  const fmtWk = new Intl.DateTimeFormat('en-US', { timeZone: 'Asia/Shanghai', weekday: 'short' });
  const fmtMonDay = new Intl.DateTimeFormat('en-US', { timeZone: 'Asia/Shanghai', month: 'short', day: 'numeric' });
  const csrf = document.querySelector('meta[name="om-csrf"]').content;

  const STATUS_VALUES = new Set(['ok', 'none', 'attention', 'unavailable']);
  const TYPE_VALUES = new Set(['ephemeral', 'canary']);
  const HEALTH_STATES = new Set(['healthy', 'failing', 'starting', 'unknown', 'stale', 'expired']);
  const LOCAL_STATES = new Set(['active', 'starting', 'stopping', 'inactive', 'failed', 'unknown', 'stale']);
  const PROBE_STATUSES = new Set(['ok', 'failed', 'skipped', 'unknown', 'stale']);
  const EDGE_STATES = new Set(['active', 'absent', 'failing', 'expired', 'unknown', 'stale']);
  const HEALTH_SUMMARY_STATUSES = new Set(['ok', 'stale', 'unavailable']);
  const REASON_RE = /^[A-Za-z0-9_.:-]{1,64}$/;
  const { preview, viewer, reservedLabels } = C.deployment;
  const RESERVED_HOSTS = new Set([viewer, ...reservedLabels.map(label => label + '.' + preview)]);
  const ID_RE = /^[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?$/;
  const PROJECT_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$/;
  const validHost = host => host.endsWith('.' + preview) &&
    /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(host.slice(0, -preview.length - 1));
  const TIMESTAMP_RE = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})$/;
  const codePointLength = value => [...value].length;

  const timestamp = value => {
    if (typeof value !== 'string' || !TIMESTAMP_RE.test(value) || !Number.isFinite(Date.parse(value))) {
      throw new TypeError('Invalid preview time');
    }
    return new Date(value);
  };

  const shortChinaTime = (date, now) => {
    if (fmtDate.format(date) === fmtDate.format(now)) return fmtHM.format(date);
    if (Math.abs(date - now) < 6 * 86400000) return fmtWk.format(date) + ' ' + fmtHM.format(date);
    return fmtMonDay.format(date);
  };

  const formatDuration = totalMinutes => {
    const minutes = Math.max(0, Math.round(totalMinutes));
    if (minutes >= 2880) {
      const days = Math.floor(minutes / 1440);
      const remHours = Math.floor((minutes % 1440) / 60);
      return remHours ? `${days}d ${remHours}h` : `${days}d`;
    }
    if (minutes >= 60) {
      const hours = Math.floor(minutes / 60);
      const remMins = minutes % 60;
      return remMins ? `${hours}h ${remMins}m` : `${hours}h`;
    }
    return `${minutes}m`;
  };

  const timeLeft = (item, now) => {
    if (item.expired) {
      return { pct: 0, text: 'expired, awaiting cleanup', expired: true, endingSoon: false };
    }
    const remainingMs = Math.max(0, item.expiresAt - now);
    const minutes = Math.max(1, Math.ceil(remainingMs / 60000));
    const pct = Math.max(0, Math.min(100, (100 * minutes) / item.ttlMinutes));
    const text = formatDuration(minutes) + ' left of ' + formatDuration(item.ttlMinutes);
    return { pct, text, expired: false, endingSoon: pct < 25 };
  };

  const optionalTimestamp = value => (value == null ? null : timestamp(value));

  const optionalReason = value => {
    if (value == null) return null;
    if (typeof value !== 'string' || !REASON_RE.test(value)) {
      throw new TypeError('Invalid preview state reason');
    }
    return value;
  };

  const validatePart = (raw, allowed, key) => {
    if (raw == null) return { state: 'unknown', reason: null, observedAt: null };
    if (typeof raw !== 'object' || Array.isArray(raw) || typeof raw[key] !== 'string' || !allowed.has(raw[key])) {
      throw new TypeError('Invalid preview ' + key);
    }
    return {
      state: raw[key],
      reason: optionalReason(raw.reason),
      observedAt: optionalTimestamp(raw.observed_at),
    };
  };

  const validateHealth = raw => {
    if (raw == null) return { state: 'unknown', reason: null, failingSince: null, observedAt: null };
    const part = validatePart(raw, HEALTH_STATES, 'state');
    return { ...part, failingSince: optionalTimestamp(raw.failing_since) };
  };

  const validateProbe = raw => {
    if (raw == null) return { status: 'unknown', code: null, reason: null, observedAt: null };
    const part = validatePart(raw, PROBE_STATUSES, 'status');
    let code = null;
    if (raw.code != null) {
      if (!Number.isInteger(raw.code) || raw.code < 100 || raw.code > 599) {
        throw new TypeError('Invalid preview probe code');
      }
      code = raw.code;
    }
    return { status: part.state, code, reason: part.reason, observedAt: part.observedAt };
  };

  const validateItem = raw => {
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
      throw new TypeError('Invalid preview record');
    }
    if (typeof raw.id !== 'string' || !ID_RE.test(raw.id) ||
        typeof raw.hostname !== 'string' || !validHost(raw.hostname) ||
        RESERVED_HOSTS.has(raw.hostname) ||
        typeof raw.project !== 'string' || !PROJECT_RE.test(raw.project)) {
      throw new TypeError('Invalid preview identity');
    }
    if (typeof raw.type !== 'string' || !TYPE_VALUES.has(raw.type) || raw.access !== 'public') {
      throw new TypeError('Invalid preview attributes');
    }
    if (!Number.isInteger(raw.port) || raw.port < 20000 || raw.port > 20999) {
      throw new TypeError('Invalid preview port');
    }
    if (!Number.isInteger(raw.ttl_minutes) || raw.ttl_minutes < 2 || raw.ttl_minutes > 10080) {
      throw new TypeError('Invalid preview lifetime');
    }
    if (typeof raw.expired !== 'boolean') {
      throw new TypeError('Invalid preview expiry flag');
    }
    return {
      id: raw.id,
      project: raw.project,
      type: raw.type,
      hostname: raw.hostname,
      port: raw.port,
      access: raw.access,
      ttlMinutes: raw.ttl_minutes,
      expiresAt: timestamp(raw.expires_at),
      expired: raw.expired,
      openUrl: 'https://' + raw.hostname + '/',
      health: validateHealth(raw.health),
      local: validatePart(raw.local, LOCAL_STATES, 'state'),
      probe: validateProbe(raw.probe),
      edge: validatePart(raw.edge, EDGE_STATES, 'state'),
    };
  };

  const validateFailed = raw => {
    if (!raw || typeof raw !== 'object' || Array.isArray(raw) ||
        typeof raw.name !== 'string' || !raw.name.length || raw.name.length > 320 || codePointLength(raw.name) > 160 ||
        typeof raw.reason !== 'string' || !raw.reason.length || raw.reason.length > 160 || codePointLength(raw.reason) > 80) {
      throw new TypeError('Invalid failed preview record');
    }
    return { name: raw.name, reason: raw.reason };
  };

  const wholeCount = (value, label) => {
    if (!Number.isSafeInteger(value) || value < 0) throw new TypeError('Invalid ' + label);
    return value;
  };

  const validatePayload = raw => {
    if (!raw || typeof raw !== 'object' || Array.isArray(raw) ||
        typeof raw.status !== 'string' || !STATUS_VALUES.has(raw.status) ||
        typeof raw.available !== 'boolean' || typeof raw.truncated !== 'boolean' ||
        !Array.isArray(raw.items) || !Array.isArray(raw.failed)) {
      throw new TypeError('Invalid previews payload');
    }
    if (raw.reason != null && (typeof raw.reason !== 'string' || raw.reason.length > 320 || codePointLength(raw.reason) > 160)) {
      throw new TypeError('Invalid previews reason');
    }
    if (raw.health_status != null && (typeof raw.health_status !== 'string' || !HEALTH_SUMMARY_STATUSES.has(raw.health_status))) {
      throw new TypeError('Invalid previews health status');
    }
    const items = raw.items.map(validateItem);
    if (new Set(items.map(item => item.id)).size !== items.length) {
      throw new TypeError('Duplicate preview id');
    }
    const failed = raw.failed.map(validateFailed);
    return {
      status: raw.status,
      available: raw.available,
      reason: raw.reason ?? null,
      observedAt: timestamp(raw.observed_at),
      healthStatus: raw.health_status ?? 'unavailable',
      healthObservedAt: optionalTimestamp(raw.health_observed_at),
      items,
      count: wholeCount(raw.count, 'count'),
      runningCount: wholeCount(raw.running_count, 'running count'),
      expiredCount: wholeCount(raw.expired_count, 'expired count'),
      failed,
      failedCount: wholeCount(raw.failed_count, 'failed count'),
      truncated: raw.truncated,
      omitted: wholeCount(raw.omitted, 'omitted count'),
    };
  };

  const selectedPreview = () => {
    const id = location.pathname.slice('/previews/'.length);
    return ID_RE.test(id) ? id : null;
  };
  const detailHref = id => id ? '/previews/' + id : '/previews';

  const LOCAL_META = {
    active: ['ok', 'running'],
    starting: ['review', 'starting'],
    stopping: ['warn', 'stopping'],
    inactive: ['danger', 'stopped'],
    failed: ['danger', 'failed'],
    stale: ['warn', 'stale'],
    unknown: ['unknown', 'unknown'],
  };

  const EDGE_META = {
    active: ['ok', 'routed'],
    absent: ['danger', 'not routed'],
    failing: ['danger', 'failing'],
    expired: ['warn', 'expired'],
    stale: ['warn', 'stale'],
    unknown: ['unknown', 'unknown'],
  };

  const healthMark = (item, left, nowDate) => {
    if (left.expired || item.health.state === 'expired') return C.st('warn', 'expired, awaiting cleanup');
    switch (item.health.state) {
      case 'healthy':
        return C.st('ok', 'healthy');
      case 'failing':
        return C.st('danger', item.health.failingSince
          ? 'failing since ' + shortChinaTime(item.health.failingSince, nowDate)
          : 'failing');
      case 'starting':
        return C.st('review', 'starting');
      case 'stale':
        return C.st('warn', 'health stale');
      default:
        return C.st('unknown', 'health unknown');
    }
  };

  const observedLabel = (part, nowDate) => {
    if (part.state === 'stale') {
      return part.observedAt ? 'stale (' + shortChinaTime(part.observedAt, nowDate) + ')' : 'stale';
    }
    return part.observedAt ? shortChinaTime(part.observedAt, nowDate) : 'not observed';
  };

  const probeLabel = (probe, nowDate) => {
    let words = 'not observed';
    if (probe.status === 'ok') words = probe.code ? 'HTTP ' + probe.code : 'ok';
    else if (probe.status === 'failed') words = probe.code ? 'failed (HTTP ' + probe.code + ')' : 'failed';
    else if (probe.status === 'skipped') words = 'skipped';
    else if (probe.status === 'stale') words = 'stale';
    if (!probe.observedAt) return words;
    return `${words} · ${shortChinaTime(probe.observedAt, nowDate)}`;
  };

  const expiryBar = left => {
    const suffix = left.endingSoon ? ' · ending soon' : '';
    const label = (left.endingSoon ? C.sg('warn') + ' ' : '') + C.esc(left.text + suffix);
    return `<div class="prev-ttl">
      <div class="tt"><span>Time left</span><b>${label}</b></div>
      ${left.expired ? '' : `<div class="gauge-bar" role="progressbar" aria-label="Time left" aria-valuemin="0" aria-valuemax="100"
          aria-valuenow="${Math.round(left.pct)}" aria-valuetext="${C.esc(left.text + suffix)}">
        <div class="gauge-fill${left.endingSoon ? ' warn-ttl' : ''}" data-ttl-pct="${Math.round(left.pct)}"></div>
      </div>`}
    </div>`;
  };

  const openLink = (item, label, cls, focusId) =>
    `<a class="btn pri ${cls}" href="${C.url(item.openUrl)}" target="_blank" rel="noopener noreferrer"
      data-focus-id="${C.esc(focusId)}" aria-label="${C.esc(label === 'Open' ? 'Open preview ' + item.hostname : label)}"><span>${C.esc(label)}</span>${C.ic('prev', 'ic-sm')}</a>`;

  // ---- markup builders (helpers escape their own string arguments; template literals escape once) ----
  const renderCard = (item, selectedId, nowDate) => {
    const selected = item.id === selectedId;
    const left = timeLeft(item, nowDate);
    return `<article class="prev-card${selected ? ' is-sel' : ''}">
      <div class="prev-top">
        <a class="prev-host" href="${C.url(detailHref(item.id))}" data-prev-detail="${C.esc(item.id)}"
          data-focus-id="preview-${C.esc(item.id)}"${selected ? ' aria-current="page"' : ''}>${C.esc(item.hostname)}</a>
        <span class="t-m">${C.esc(item.type)}</span>
      </div>
      <div class="prev-meta"><span>${C.repo(item.project)}</span></div>
      ${expiryBar(left)}
      ${left.expired ? '' : openLink(item, 'Open', 'card-open-btn', 'open-preview-' + item.id)}
    </article>`;
  };

  const renderDrawer = (item, nowDate) => {
    const left = timeLeft(item, nowDate);
    const [lTone, lWord] = LOCAL_META[item.local.state] || LOCAL_META.unknown;
    const [eTone, eWord] = EDGE_META[item.edge.state] || EDGE_META.unknown;
    return `<aside class="drw" aria-label="Preview detail: ${C.esc(item.id)}" data-prev-drawer>
      <div class="drw-hd">
        <div>
          <h3>${C.esc(item.id)}</h3>
          <div class="sub">${C.repo(item.project)}</div>
        </div>
        <button type="button" class="btn ghost ibtn sm" data-prev-close data-focus-id="preview-close" aria-label="Close detail">${C.ic('close', 'ic-xs')}</button>
      </div>
      <div class="drw-body">
        <div class="drw-sec">
          ${left.expired ? `<span class="t-h">${C.esc(left.text)}</span>` : openLink(item, 'Open the preview', '', 'preview-drawer-open')}
        </div>
        <details class="disc quiet-fold" data-prev-technical>
          <summary data-focus-id="preview-technical"><span>Technical details</span><span class="sum-r">port ${item.port} · ${C.esc(item.access)}</span></summary>
          <div class="quiet-fold-body" data-prev-health-detail>
            <dl class="kv-grid prev-kv">
              <dt>Address</dt>
              <dd><code>${C.esc(item.openUrl)}</code></dd>
              <dt>Type</dt>
              <dd>${C.esc(item.type)} · ${C.esc(left.text)}</dd>
              <dt>Port</dt>
              <dd><code>${item.port}</code></dd>
              <dt>Access</dt>
              <dd>${C.esc(item.access)}</dd>
              <dt>${left.expired ? 'Expired' : 'Expires'}</dt>
              <dd>${C.esc(shortChinaTime(item.expiresAt, nowDate))}</dd>
              <dt>Health</dt>
              <dd>${healthMark(item, left, nowDate)}</dd>
              <dt>Local unit</dt>
              <dd><span class="prev-state">${C.sg(lTone)}<span>${C.esc(lWord)} · ${C.esc(observedLabel(item.local, nowDate))}</span></span></dd>
              <dt>Health check</dt>
              <dd>${C.esc(probeLabel(item.probe, nowDate))}</dd>
              <dt>Edge route</dt>
              <dd><span class="prev-state">${C.sg(eTone)}<span>${C.esc(eWord)} · ${C.esc(observedLabel(item.edge, nowDate))}</span></span></dd>
            </dl>
          </div>
        </details>
      </div>
    </aside>`;
  };

  const renderMarkup = (data, selectedId, options = {}) => {
    const loadError = options.loadError || '';
    const now = options.now || new Date();
    const items = data ? data.items : [];
    const selected = selectedId ? items.find(x => x.id === selectedId) || null : null;

    const failedAlert = data && data.failed.length
      ? `<div class="alert warn" role="status" data-prev-failed>${C.sg('warn')}<div><b>${data.failedCount} unreadable ${data.failedCount === 1 ? 'record' : 'records'} skipped</b> · ${C.esc(data.failed.map(entry => `${entry.name} (${entry.reason})`).join(', '))}</div></div>`
      : '';
    const truncatedAlert = data && data.truncated
      ? `<div class="alert warn" role="status" data-prev-truncated>${C.sg('warn')}<div><b>Preview list incomplete</b> · ${data.omitted} omitted</div></div>`
      : '';

    let bodyHtml = '';
    if (loadError) {
      bodyHtml = `<div class="alert warn" role="status" data-prev-error>${C.sg('warn')}<div><b>Previews could not be read.</b> ${C.esc(loadError)}</div></div>`;
    } else if (!data.available) {
      bodyHtml = `<section class="panel"><div class="empty" data-prev-unavailable>
        <span class="eg">${C.ic('prev')}</span>
        <b>not collected</b>
        <span>The local preview registry is not collected on this machine.</span>
      </div></section>`;
    } else if (!items.length) {
      bodyHtml = `<section class="panel"><div class="empty" data-prev-empty>
        <span class="eg">${C.ic('prev')}</span>
        <b>No previews running. Ask an agent to start one.</b>
      </div></section>`;
    } else {
      const cardsHtml = items.map(item => renderCard(item, selected ? selected.id : null, now)).join('');
      const drawerHtml = selected ? renderDrawer(selected, now) : '';
      bodyHtml = `<div class="prev-split${selected ? '' : ' no-drw'}">
        <div class="prev-grid">${cardsHtml}</div>
        ${drawerHtml}
      </div>`;
    }

    return `<main class="dash" aria-label="Previews">${failedAlert}${truncatedAlert}${bodyHtml}</main>`;
  };

  // ---- mount & controller ----
  const applyWidths = scope => {
    for (const fill of scope.querySelectorAll('[data-ttl-pct]')) {
      const pct = Number(fill.dataset.ttlPct);
      if (Number.isFinite(pct)) fill.style.width = Math.max(0, Math.min(100, pct)) + '%';
    }
  };

  const fetchPreviews = async () => {
    const res = await fetch('/api/previews', {
      credentials: 'same-origin', cache: 'no-store', redirect: 'error', headers: { 'X-OM-CSRF': csrf },
    });
    if (!res.ok) throw new Error('Previews read failed');
    return validatePayload(await res.json());
  };

  const mountPreviews = element => {
    let data = null;
    let fetchedAt = new Date();
    let selected = selectedPreview();
    let pending = false;
    let refreshFailed = false;

    const paint = (preserveDetail = false) => {
      const focus = preserveDetail && element.contains(document.activeElement)
        ? document.activeElement.dataset.focusId : null;
      const opened = preserveDetail && element.querySelector('[data-prev-technical][open]');
      const fragment = Site.nodes(renderMarkup(data, selected, {
        loadError: data ? '' : 'The local preview registry could not be read.',
        now: fetchedAt,
      }));
      applyWidths(fragment);
      const technical = fragment.querySelector('[data-prev-technical]');
      if (opened && technical) technical.open = true;
      element.replaceChildren(fragment);
      if (focus) element.querySelector('[data-focus-id="' + CSS.escape(focus) + '"]')?.focus({ preventScroll: true });
    };

    const report = (status, tone = 'ok', live) => Site.setStatus(element, { subject: 'prev', status, tone, live });

    const select = id => {
      if (selected === id) return;
      const previous = selected;
      selected = id;
      history.pushState(null, '', detailHref(id));
      paint();
      const focus = id ? element.querySelector('[data-prev-close]') :
        element.querySelector('[data-prev-detail="' + CSS.escape(previous) + '"]');
      focus?.focus({ preventScroll: true });
    };

    const refresh = async () => {
      if (pending) return;
      pending = true;
      if (data) report(refreshFailed ? 'Reconnecting…' : 'Updating…', 'ok', 'busy');
      try {
        data = await fetchPreviews();
        refreshFailed = false;
        fetchedAt = new Date();
        paint(true);
        if (!data.available) {
          report('Previews · not collected', 'warn');
        } else {
          report(`Previews · ${data.runningCount} running`, data.failedCount || data.truncated ? 'warn' : 'ok');
        }
      } catch {
        refreshFailed = true;
        if (data) report('Refresh failed · showing last read', 'warn', 'stale');
        else {
          fetchedAt = new Date();
          paint();
          report('Previews · not read', 'warn', 'stale');
        }
      } finally {
        pending = false;
      }
    };

    element.addEventListener('click', event => {
      if (event.target.closest('[data-prev-close]')) {
        select(null);
        return;
      }
      const detail = event.target.closest('[data-prev-detail]');
      if (!detail || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      select(detail.dataset.prevDetail);
    });

    element.addEventListener('keydown', event => {
      if (event.key === 'Escape' && selected) select(null);
    });

    window.addEventListener('popstate', () => {
      selected = selectedPreview();
      paint();
    });

    const refreshVisible = () => {
      if (!document.hidden && element.isConnected) refresh();
    };
    const interval = setInterval(() => {
      if (!element.isConnected) clearInterval(interval);
      else refreshVisible();
    }, REFRESH_MS);
    document.addEventListener('visibilitychange', refreshVisible);
    window.addEventListener('pageshow', event => {
      if (event.persisted) refreshVisible();
    });
    return refresh();
  };

  Site.mount('previews-page', mountPreviews);
})();
