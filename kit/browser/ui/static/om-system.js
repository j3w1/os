// System and Machine page adapter (renovation slice Y + #856 slice 1).
// Loaded as a same-origin module after om-ui.js and om-site.js.
// Registers `system-network` and `system-machine` via CESite.mount() before DOMContentLoaded.
// On-request reads only: fetches GET /api/system on page open and when Refresh is pressed.
// The Machine readouts use the same request as the rest of the page.
(() => {
  'use strict';

  const C = window.CEUI;
  const S = window.CESite;
  if (!C || !S || typeof S.mount !== 'function' || typeof S.nodes !== 'function') return;

  // Turn markup into DOM nodes via CESite.nodes, applying any inline style declarations through CSSOM
  // so strict `style-src 'self'` CSP stays clean.
  const nodes = markup => {
    const safe = markup.replace(/\sstyle="([^"]*)"/g, ' data-om-css="$1"');
    const frag = S.nodes(safe);
    for (const node of frag.querySelectorAll('[data-om-css]')) {
      const css = node.getAttribute('data-om-css') || '';
      node.removeAttribute('data-om-css');
      for (const decl of css.split(';')) {
        const colon = decl.indexOf(':');
        if (colon <= 0) continue;
        const prop = decl.slice(0, colon).trim();
        const val = decl.slice(colon + 1).trim();
        if (prop && val) node.style.setProperty(prop, val);
      }
    }
    return frag;
  };

  const hmFmt = new Intl.DateTimeFormat('en-GB', {
    timeZone: 'Asia/Shanghai', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
  });
  const csrf = () => (document.querySelector('meta[name="om-csrf"]') || {}).content || '';

  const PLACE_LINKS = Object.freeze([
    ['work', 'Work', 'work-opt1', '/'],
    ['browser', 'Browser', 'globe', '/browser'],
    ['phone', 'Phone', 'phone', '/phone'],
  ]);
  const { dev, edge, workstations, viewer, preview } = C.deployment;
  const SLUG_FOR_NODE = Object.freeze({
    ...Object.fromEntries(workstations.map(name => [name, name])),
    dev, ...(edge ? { edge } : {}), fold: 'phone',
  });
  const NODE_SLUGS = Object.freeze(Object.fromEntries(
    Object.entries(SLUG_FOR_NODE).map(([key, slug]) => [slug, key])));
  const devices = [...workstations, 'fold'];
  const LINK_ORDER = Object.freeze(edge ? [...devices, 'edge'] : devices);
  const LINK_META = Object.freeze(Object.fromEntries(LINK_ORDER.map(key => {
    const label = SLUG_FOR_NODE[key];
    return [key, Object.freeze({ label, name: key === 'edge' ? `dev ↔ ${label}` : `${label} ↔ dev` })];
  })));
  const LAT_WIN = 150;
  const LAT_WARN_MS = 150;
  const LAT_YMIN = 250;
  const LAT_STEP_MS = 2000;
  const NODE_LABELS = SLUG_FOR_NODE;
  const MON_HOST = Object.freeze({
    dev, edge,
    hermes: 'Hermes',
    relay: 'Telegram relay',
    orca: 'Orca',
    tailnet: 'Tailscale',
    secrets: 'Secrets',
    admin: 'OS administrator',
    monitor: 'OS monitor',
  });
  const OWNER_HINT_KEYS = new Set(['relay/custody', 'relay/identity', 'relay/token', 'dev/release', 'admin/store']);
  const VALID_FINDING_LEVELS = new Set(['PASS', 'INFO', 'WARN', 'FAIL', 'UNKNOWN', 'PAUSED', 'MAINTENANCE', 'DEFERRED']);
  const MONITOR_FINDING_KEY = /^[a-z][a-z0-9-]{0,31}\/[a-z0-9][A-Za-z0-9._:@+/\\-]{0,150}$/;
  const GiB = 1024 ** 3;
  const MiB = 1024 ** 2;

  // ---- boundary validators ----
  const safeText = (v, max = 160, fallback = '') => {
    if (typeof v !== 'string') return fallback;
    const s = v.replace(/[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/g, '').trim();
    return s.length > max ? s.slice(0, max) : s;
  };
  const safeNum = (v, fallback = null) => (typeof v === 'number' && Number.isFinite(v) ? v : fallback);
  const monTone = level => {
    const u = typeof level === 'string' ? level.toUpperCase() : '';
    if (u === 'FAIL') return 'danger';
    if (u === 'WARN') return 'warn';
    if (u === 'INFO') return 'info';
    if (u === 'PASS') return 'ok';
    return 'unknown';
  };
  const chinaHM = epochOrStr => {
    if (typeof epochOrStr === 'string') {
      if (/^(?:[01]\d|2[0-3]):[0-5]\d$/.test(epochOrStr)) return epochOrStr;
      const parsed = Date.parse(epochOrStr);
      if (Number.isFinite(parsed)) return hmFmt.format(new Date(parsed));
      return '';
    }
    if (typeof epochOrStr === 'number' && Number.isFinite(epochOrStr) && epochOrStr > 0) {
      const ms = epochOrStr > 1e11 ? epochOrStr : epochOrStr * 1000;
      const date = new Date(ms);
      return Number.isFinite(date.getTime()) ? hmFmt.format(date) : '';
    }
    return '';
  };
  const fmtGiB = (bytes, digits = 1) => +(safeNum(bytes, 0) / GiB).toFixed(digits);
  const fmtSpace = bytes => {
    const n = safeNum(bytes, 0);
    if (n >= GiB) return `${Math.round(n / GiB)} GiB`;
    return `${Math.round(n / MiB)} MiB`;
  };
  const fmtBytesCompact = bytes => {
    const n = safeNum(bytes, 0);
    if (n >= GiB) return `${(n / GiB).toFixed(1)} GiB`;
    if (n >= MiB) return `${(n / MiB).toFixed(1)} MiB`;
    if (n >= 1024) return `${Math.round(n / 1024)} KiB`;
    return `${Math.max(0, Math.round(n))} B`;
  };
  const pctClamp = v => Math.max(0, Math.min(100, safeNum(v, 0)));
  const fmtPct = v => (Number.isInteger(v) ? String(v) : v.toFixed(1));

  // ---- top bar (R5: Dashboard convention — no inert chevron, Stop or More; unsourced inbox removed) ----
  const closePlaceMenu = (page, { restoreFocus = false } = {}) => {
    const bar = page?.querySelector(':scope > .utb');
    const menu = bar?.querySelector('[data-place-menu]');
    const btn = bar?.querySelector('[data-place-toggle]');
    if (!menu) return false;
    menu.remove();
    if (btn) {
      btn.setAttribute('aria-expanded', 'false');
      if (restoreFocus) btn.focus({ preventScroll: true });
    }
    return true;
  };

  const openPlaceMenu = (page, { focus = true } = {}) => {
    const bar = page?.querySelector(':scope > .utb');
    const wrap = bar?.querySelector('.utb-place-wrap');
    const btn = bar?.querySelector('[data-place-toggle]');
    if (!bar || !wrap || !btn) return;
    for (const existing of wrap.querySelectorAll('[data-place-menu]')) existing.remove();
    const placeMarkup = `<div class="menu utb-place-menu" id="sys-place-menu" data-place-menu role="menu" aria-label="Switch page" style="left:0;right:auto;min-width:160px">${PLACE_LINKS.map(([key, label, icon, href]) =>
      `<a class="menu-item" role="menuitem" href="${C.url(href)}"${key === 'work' ? ' aria-current="page"' : ''}>${C.ic(icon, 'ic-sm')}<span>${C.esc(label)}</span></a>`
    ).join('')}</div>`;
    wrap.append(nodes(placeMarkup));
    btn.setAttribute('aria-expanded', 'true');
    if (focus) wrap.querySelector('[data-place-menu] a.menu-item')?.focus({ preventScroll: true });
  };

  const configureSystemTopBar = page => {
    const bar = page?.querySelector(':scope > .utb');
    if (!bar || bar.dataset.sysBarConfigured === '1') return;
    bar.dataset.sysBarConfigured = '1';

    // Wire narrow (<600px) place switcher to the native routes.
    const placeBtn = bar.querySelector('.utb-place');
    if (placeBtn) {
      const wrap = document.createElement('span');
      wrap.className = 't-sel-wrap utb-place-wrap';
      placeBtn.setAttribute('aria-expanded', 'false');
      placeBtn.setAttribute('aria-controls', 'sys-place-menu');
      placeBtn.setAttribute('data-place-toggle', '');
      placeBtn.replaceWith(wrap);
      wrap.append(placeBtn);
    }

    bar.addEventListener('click', e => {
      const placeToggle = e.target.closest && e.target.closest('[data-place-toggle]');
      if (placeToggle) {
        if (bar.querySelector('[data-place-menu]')) closePlaceMenu(page);
        else {
          S.closeMoreMenu?.(page);
          openPlaceMenu(page, { focus: true });
        }
      }
    });

    document.addEventListener('click', e => {
      if (!bar.isConnected) return;
      if (!e.target.closest || !e.target.closest('.utb-place-wrap')) closePlaceMenu(page);
    });

    document.addEventListener('keydown', e => {
      if (e.key !== 'Escape' || !bar.isConnected) return;
      closePlaceMenu(page, { restoreFocus: true });
    });
  };

  const syncTopBar = (page, el, barOpts) => {
    configureSystemTopBar(page);
    S.setStatus(el, { subject: 'sys', status: safeText(barOpts.status, 80, 'System'), tone: barOpts.tone });
  };

  // ---- on-request API fetch ----
  const apiGet = async path => {
    const res = await fetch(path, {
      method: 'GET',
      credentials: 'same-origin',
      cache: 'no-store',
      redirect: 'error',
      headers: { 'X-OM-CSRF': csrf() },
    });
    if (!res.ok) throw new Error('HTTP ' + res.status);
    return res.json();
  };

  // ---- shared data extraction ----
  const computeMemory = memDoc => {
    const empty = {
      checked: false, ramApps: 0, ramCache: null, ramFree: null, ramTotal: 0,
      ramPct: 0, appsWidthPct: 0, cacheWidthPct: 0, chartRemainingPct: 0,
      chartAppsGiB: 0, chartCacheGiB: 0, chartRemainingGiB: 0, chartAriaLabel: '',
    };
    if (!memDoc || memDoc.checked !== true || !memDoc.memory_bytes || typeof memDoc.memory_bytes !== 'object') {
      return empty;
    }
    const mb = memDoc.memory_bytes;
    const tot = safeNum(mb.MemTotal, 0);
    if (tot <= 0) return empty;
    const availRaw = safeNum(mb.MemAvailable, null);
    const freeRaw = safeNum(mb.MemFree, null);
    if (availRaw === null && freeRaw === null) return empty;
    const availBytes = Math.max(0, Math.min(tot, availRaw !== null ? availRaw : freeRaw));
    const freeBytes = freeRaw !== null ? Math.max(0, Math.min(tot, freeRaw)) : null;
    const appsBytes = Math.max(0, tot - availBytes);
    const cachedRaw = safeNum(mb.Cached, null);
    const buffersRaw = safeNum(mb.Buffers, null);
    const measuredCacheBytes = (cachedRaw !== null || buffersRaw !== null)
      ? Math.max(0, cachedRaw || 0) + Math.max(0, buffersRaw || 0)
      : null;

    // Legend preserves exact measured /proc/meminfo quantities (including Cached+Buffers and MemFree).
    const ramTotal = fmtGiB(tot, 1);
    const ramApps = fmtGiB(appsBytes, 1);
    const ramCache = measuredCacheBytes !== null ? fmtGiB(measuredCacheBytes, 1) : null;
    const ramFree = freeBytes !== null ? fmtGiB(freeBytes, 1) : null;
    const ramPct = Math.round(pctClamp((appsBytes / tot) * 100));

    // Separate non-overlapping raw-byte chart calculation preserving MemTotal = 100%.
    const chartAppsBytes = appsBytes;
    const chartFreeBytes = freeBytes !== null ? Math.min(freeBytes, Math.max(0, tot - chartAppsBytes)) : 0;
    const chartCacheBytes = measuredCacheBytes !== null
      ? Math.min(measuredCacheBytes, Math.max(0, tot - chartAppsBytes - chartFreeBytes))
      : 0;
    const chartRemainingBytes = Math.max(0, tot - chartAppsBytes - chartCacheBytes);
    const appsWidthPct = +pctClamp((chartAppsBytes / tot) * 100).toFixed(1);
    const cacheWidthPct = +Math.min(
      Math.max(0, +(100 - appsWidthPct).toFixed(1)),
      pctClamp((chartCacheBytes / tot) * 100),
    ).toFixed(1);
    const chartRemainingPct = +Math.max(0, +(100 - appsWidthPct - cacheWidthPct).toFixed(1)).toFixed(1);
    const chartAppsGiB = fmtGiB(chartAppsBytes, 1);
    const chartCacheGiB = fmtGiB(chartCacheBytes, 1);
    const chartRemainingGiB = fmtGiB(chartRemainingBytes, 1);
    const chartAriaLabel = `RAM: apps ${chartAppsGiB}, cache ${chartCacheGiB}, free ${chartRemainingGiB} of ${ramTotal} GiB`;

    return {
      checked: true, ramApps, ramCache, ramFree, ramTotal, ramPct,
      appsWidthPct, cacheWidthPct, chartRemainingPct,
      chartAppsGiB, chartCacheGiB, chartRemainingGiB, chartAriaLabel,
    };
  };

  const allowOwnerHint = (key, level, detail) => {
    if (!OWNER_HINT_KEYS.has(key) || (level !== 'WARN' && level !== 'FAIL')) return false;
    if (key === 'dev/release') {
      const head = detail ? detail.split(/\s+/, 1)[0] : '';
      if (level !== 'WARN' || head !== 'CHECKOUT_NEWER') return false;
    }
    return true;
  };

  const extractMonitor = mf => {
    const empty = (status, reason, incomplete = false) => ({
      available: false, status, reason, incomplete, sweepHM: '', byKey: {}, items: [],
      lookItems: [], diskLookItems: [], machineLookItems: [],
      memPressureItem: null, memPressureBlind: null, omitted: 0, complete: false,
    });
    if (!mf || typeof mf !== 'object') return empty('missing', 'missing');
    const rawStatus = safeText(mf.status, 32, '').toLowerCase();
    const rawReason = safeText(mf.reason, 80, '').toLowerCase();
    if (mf.available !== true || !Array.isArray(mf.items)) {
      const status = rawStatus || rawReason || 'missing';
      const incomplete = mf.incomplete === true || status === 'oversized';
      return empty(status, rawReason || status, incomplete);
    }
    const sweepHM = chinaHM(mf.sweep_at);
    const rawOmitted = Number.isSafeInteger(mf.omitted) && mf.omitted > 0 ? mf.omitted : 0;
    const byKey = Object.create(null);
    const items = [];
    let invalidCount = 0;
    for (const raw of mf.items) {
      if (!raw || typeof raw !== 'object') {
        invalidCount += 1;
        continue;
      }
      // Same full identifier grammar as the monitor and API, without truncating keys.
      const key = raw.key;
      const rawLevel = safeText(raw.level, 16, '').toUpperCase();
      const words = safeText(raw.words, 280, '');
      if (typeof key !== 'string' || MONITOR_FINDING_KEY.exec(key)?.[0] !== key
          || Object.hasOwn(byKey, key) || !VALID_FINDING_LEVELS.has(rawLevel) || !words) {
        invalidCount += 1;
        continue;
      }
      const detail = safeText(raw.detail, 240, '');
      const allowHint = allowOwnerHint(key, rawLevel, detail);
      const item = {
        key,
        level: rawLevel,
        detail,
        words,
        hint: allowHint ? safeText(raw.hint, 240, '') : '',
        command: allowHint ? safeText(raw.command, 160, '') : '',
        judgedHM: chinaHM(raw.judged_at) || sweepHM,
      };
      if (key === 'dev/pressure:memory') {
        if (typeof raw.sustained === 'boolean') item.sustained = raw.sustained;
        const phase = safeText(raw.phase, 16, '').toLowerCase();
        if (phase === 'ok' || phase === 'pending' || phase === 'open') item.phase = phase;
        const sampleState = safeText(raw.sample_state, 20, '').toLowerCase();
        if (sampleState === 'ok' || sampleState === 'pending' || sampleState === 'active'
            || sampleState === 'recovering' || sampleState === 'unobserved') {
          item.sampleState = sampleState;
        }
        if (Number.isSafeInteger(raw.bad_sweeps) && raw.bad_sweeps >= 0) item.badSweeps = raw.bad_sweeps;
        if (Number.isSafeInteger(raw.good_sweeps) && raw.good_sweeps >= 0) item.goodSweeps = raw.good_sweeps;
        if (Number.isSafeInteger(raw.recover_sweeps) && raw.recover_sweeps >= 1) item.recoverSweeps = raw.recover_sweeps;
        const causeDetail = safeText(raw.cause_detail, 240, '');
        if (causeDetail) item.causeDetail = causeDetail;
        const currentDetail = safeText(raw.current_detail, 240, '');
        if (currentDetail) item.currentDetail = currentDetail;
        const sinceHM = chinaHM(raw.since);
        if (sinceHM) item.sinceHM = sinceHM;
        const openedHM = chinaHM(raw.opened_at);
        if (openedHM) item.openedHM = openedHM;
      }
      byKey[key] = item;
      items.push(item);
    }
    const omitted = rawOmitted + invalidCount;
    const incomplete = mf.incomplete === true || omitted > 0 || rawStatus === 'partial' || rawStatus === 'oversized';
    const status = incomplete
      ? (rawStatus === 'oversized' || rawReason === 'oversized' ? 'oversized' : 'partial')
      : 'complete';
    const complete = !incomplete && items.length > 0;
    const isActionableFinding = it => (
      it.level !== 'PASS'
      && it.level !== 'DEFERRED'
      && (it.key !== 'dev/pressure:memory' || it.sustained !== false)
    );
    const lookItems = items.filter(isActionableFinding);
    const diskLookItems = lookItems.filter(it => it.key.startsWith('dev/disk:') || it.key.startsWith('dev/disk-forecast:'));
    const machineLookItems = lookItems.filter(it => (
      it.key.startsWith('dev/disk:')
      || it.key.startsWith('dev/disk-forecast:')
      || it.key === 'dev/pressure:memory'
      || it.key === 'dev/observed:pressure-memory'
    ));
    const memPressureItem = byKey['dev/pressure:memory'] || null;
    const memPressureBlind = byKey['dev/observed:pressure-memory'] || null;
    return {
      available: true,
      status,
      reason: rawReason,
      incomplete,
      sweepHM,
      byKey,
      items,
      lookItems,
      diskLookItems,
      machineLookItems,
      memPressureItem,
      memPressureBlind,
      omitted,
      complete,
    };
  };

  const extractStorage = raw => {
    if (raw === undefined || raw === null) {
      return { present: false, available: false, status: 'absent', reason: '', sweepHM: '', diskForecast: {}, spaceScan: null };
    }
    if (typeof raw !== 'object') {
      return {
        present: true, available: false, status: 'malformed', reason: 'malformed', sweepHM: '',
        diskForecast: {},
        spaceScan: { available: false, status: 'malformed', reason: 'malformed', folders: [], files: [] },
      };
    }
    const status = safeText(raw.status, 32, '').toLowerCase() || (raw.available === true ? 'complete' : 'unavailable');
    const reason = safeText(raw.reason, 80, '').toLowerCase() || status;
    const available = raw.available === true;
    const sweepHM = chinaHM(raw.sweep_at);
    const rawFc = raw.disk_forecast && typeof raw.disk_forecast === 'object' ? raw.disk_forecast : {};
    const diskForecast = Object.create(null);
    for (const mount of ['/', '/home', '/boot']) {
      const entry = rawFc[mount];
      if (!entry || typeof entry !== 'object') {
        diskForecast[mount] = { status: 'unavailable' };
        continue;
      }
      const st = safeText(entry.status, 32, '').toLowerCase() || 'unavailable';
      diskForecast[mount] = {
        status: st,
        aliasOf: safeText(entry.alias_of, 64, ''),
        daysToFull: safeNum(entry.days_to_full, null),
        growthBpd: safeNum(entry.growth_bytes_per_day, null),
        samples: Number.isSafeInteger(entry.samples) ? entry.samples : null,
      };
    }
    const parseFolders = rawList => (Array.isArray(rawList)
      ? rawList
          .filter(f => f && typeof f === 'object' && safeText(f.label, 120, '') && safeNum(f.bytes, -1) >= 0)
          .slice(0, 16)
          .map(f => ({
            label: safeText(f.label, 120, ''),
            path: safeText(f.path, 240, '') || safeText(f.label, 120, ''),
            bytes: Math.max(0, Math.round(safeNum(f.bytes, 0))),
            collapsed: f.collapsed === true,
            otherBytes: Math.max(0, Math.round(safeNum(f.other_bytes, 0))),
            children: Array.isArray(f.children)
              ? f.children
                  .filter(c => c && typeof c === 'object' && safeText(c.label, 100, '') && safeNum(c.bytes, -1) >= 0)
                  .slice(0, 12)
                  .map(c => ({
                    label: safeText(c.label, 100, ''),
                    path: safeText(c.path, 240, '') || safeText(c.label, 100, ''),
                    bytes: Math.max(0, Math.round(safeNum(c.bytes, 0))),
                    children: Array.isArray(c.children)
                      ? c.children
                          .filter(g => g && typeof g === 'object' && safeText(g.label, 80, '') && safeNum(g.bytes, -1) >= 0)
                          .slice(0, 8)
                          .map(g => ({
                            label: safeText(g.label, 80, ''),
                            path: safeText(g.path, 240, '') || safeText(g.label, 80, ''),
                            bytes: Math.max(0, Math.round(safeNum(g.bytes, 0))),
                          }))
                      : [],
                  }))
              : [],
          }))
      : []);
    const parseFiles = rawList => (Array.isArray(rawList)
      ? rawList
          .filter(f => f && typeof f === 'object' && safeText(f.path, 240, '') && safeNum(f.bytes, -1) >= 0)
          .slice(0, 16)
          .map(f => ({
            path: safeText(f.path, 240, ''),
            bytes: Math.max(0, Math.round(safeNum(f.bytes, 0))),
          }))
      : []);
    const parseReasons = rawList => (Array.isArray(rawList)
      ? rawList.map(r => safeText(r, 48, '').toLowerCase()).filter(Boolean).slice(0, 8)
      : []);
    const rawScan = raw.space_scan && typeof raw.space_scan === 'object' ? raw.space_scan : {};
    const scanAvailable = rawScan.available === true;
    const scanStatus = safeText(rawScan.status, 32, '').toLowerCase() || (scanAvailable ? 'complete' : 'unavailable');
    const scanReason = safeText(rawScan.reason, 80, '').toLowerCase() || '';
    const folders = parseFolders(rawScan.folders);
    const files = parseFiles(rawScan.files);
    const mounts = Object.create(null);
    const rawMounts = rawScan.mounts && typeof rawScan.mounts === 'object' ? rawScan.mounts : null;
    if (rawMounts) {
      for (const mName of ['/home', '/', '/boot']) {
        const rm = rawMounts[mName];
        if (!rm || typeof rm !== 'object') continue;
        const mStatus = safeText(rm.status, 32, '').toLowerCase() || (rm.available === true ? 'complete' : 'unavailable');
        if (mStatus === 'part_of_root' || mStatus === 'shared_mount') {
          mounts[mName] = { available: false, status: mStatus, aliasOf: safeText(rm.alias_of, 64, '/'), mount: mName };
          continue;
        }
        mounts[mName] = {
          available: rm.available === true,
          status: mStatus,
          reason: safeText(rm.reason, 80, '').toLowerCase() || '',
          reasons: parseReasons(rm.reasons),
          partial: rm.partial === true || mStatus === 'partial',
          mount: safeText(rm.mount, 64, mName),
          scope: safeText(rm.scope, 80, `${mName} (owner-readable)`),
          skippedPodman: rm.skipped_podman === true,
          skippedVirtual: rm.skipped_virtual === true,
          unreadableEntries: Number.isSafeInteger(rm.unreadable_entries) && rm.unreadable_entries > 0 ? rm.unreadable_entries : 0,
          totalBytes: Math.max(0, Math.round(safeNum(rm.total_bytes, 0))),
          otherFoldersBytes: Math.max(0, Math.round(safeNum(rm.other_folders_bytes, 0))),
          otherFoldersCount: Number.isSafeInteger(rm.other_folders_count) && rm.other_folders_count > 0 ? rm.other_folders_count : 0,
          folders: parseFolders(rm.folders),
          files: parseFiles(rm.files),
        };
      }
    }
    const spaceScan = {
      available: scanAvailable,
      status: scanStatus,
      reason: scanReason,
      reasons: parseReasons(rawScan.reasons),
      partial: rawScan.partial === true || scanStatus === 'partial',
      mount: safeText(rawScan.mount, 64, '/home'),
      scope: safeText(rawScan.scope, 80, `${safeText(rawScan.mount, 64, '/home')} (owner-readable)`),
      partOfRoot: rawScan.part_of_root === true,
      root: safeText(rawScan.root, 32, '~'),
      scannedHM: chinaHM(rawScan.scanned_at),
      nextWindow: safeText(rawScan.next_window, 64, '03:00–06:00 China time'),
      skippedPodman: rawScan.skipped_podman === true,
      skippedVirtual: rawScan.skipped_virtual === true,
      unreadableEntries: Number.isSafeInteger(rawScan.unreadable_entries) && rawScan.unreadable_entries > 0 ? rawScan.unreadable_entries : 0,
      totalBytes: Math.max(0, Math.round(safeNum(rawScan.total_bytes, 0))),
      otherFoldersBytes: Math.max(0, Math.round(safeNum(rawScan.other_folders_bytes, 0))),
      otherFoldersCount: Number.isSafeInteger(rawScan.other_folders_count) && rawScan.other_folders_count > 0 ? rawScan.other_folders_count : 0,
      folders,
      files,
      mounts,
    };
    const parseMemItems = (arr, withProcs = false) => {
      if (!Array.isArray(arr)) return [];
      const out = [];
      for (const it of arr.slice(0, 16)) {
        if (!it || typeof it !== 'object') continue;
        const name = safeText(it.name, 80, '');
        const bytes = safeNum(it.bytes);
        if (!name || bytes === null || bytes < 0) continue;
        const row = { name, bytes: Math.round(bytes) };
        if (withProcs && Number.isSafeInteger(it.procs) && it.procs >= 1) row.procs = it.procs;
        out.push(row);
      }
      return out;
    };
    const parseMemSection = (rawSec, withProcs) => {
      if (!available) {
        return {
          present: true, available: false, status, reason, reasons: [], partial: false,
          cadenceS: 300, sampledHM: '', totalGroups: 0, otherBytes: 0, otherCount: 0, otherProcs: 0, otherOverflow: false, items: [],
        };
      }
      if (!rawSec || typeof rawSec !== 'object') {
        return {
          present: false, available: false, status: 'unavailable', reason: 'missing', reasons: [], partial: false,
          cadenceS: 300, sampledHM: '', totalGroups: 0, otherBytes: 0, otherCount: 0, otherProcs: 0, otherOverflow: false, items: [],
        };
      }
      const secAvailable = rawSec.available === true;
      const secStatus = safeText(rawSec.status, 32, '').toLowerCase() || (secAvailable ? 'complete' : 'unavailable');
      const secItems = parseMemItems(rawSec.items, withProcs);
      const secCadence = Number.isSafeInteger(rawSec.cadence_s) && rawSec.cadence_s > 0 ? rawSec.cadence_s : 300;
      const secReasons = parseReasons(rawSec.reasons);
      const otherBytes = Math.max(0, Math.round(safeNum(rawSec.other_bytes, 0)));
      return {
        present: true,
        available: secAvailable,
        status: secStatus,
        reason: safeText(rawSec.reason, 80, '').toLowerCase() || '',
        reasons: secReasons,
        partial: rawSec.partial === true || secStatus === 'partial',
        cadenceS: secCadence,
        sampledHM: chinaHM(rawSec.sampled_at) || sweepHM,
        totalGroups: Number.isSafeInteger(rawSec.total_groups) && rawSec.total_groups >= secItems.length ? rawSec.total_groups : secItems.length,
        otherBytes,
        otherCount: Number.isSafeInteger(rawSec.other_count) && rawSec.other_count > 0 ? rawSec.other_count : 0,
        otherProcs: withProcs && Number.isSafeInteger(rawSec.other_procs) && rawSec.other_procs > 0 ? rawSec.other_procs : 0,
        otherOverflow: withProcs && (rawSec.other_overflow === true || (secReasons.includes('group_cap') && otherBytes > 0)),
        items: secItems,
      };
    };
    const memoryServices = parseMemSection(raw.memory_services, false);
    const memoryTools = parseMemSection(raw.memory_tools, true);
    return { present: true, available, status, reason, sweepHM, diskForecast, spaceScan, memoryServices, memoryTools };
  };

  const extractPreviews = raw => {
    const p = raw && typeof raw === 'object' ? raw : {};
    if (p.available !== true || !Number.isSafeInteger(p.running_count) || p.running_count < 0) {
      return { available: false, running: null, partial: false, omitted: 0, failedCount: 0 };
    }
    const omitted = Number.isSafeInteger(p.omitted) && p.omitted > 0 ? p.omitted : 0;
    const failedCount = Number.isSafeInteger(p.failed_count) && p.failed_count > 0
      ? p.failed_count
      : (Array.isArray(p.unreadable) ? p.unreadable.length : 0);
    const partial = p.partial === true || p.truncated === true || omitted > 0 || failedCount > 0;
    return { available: true, running: p.running_count, partial, omitted, failedCount };
  };

  const nodeStatusInfo = (tailnetNodes, key) => {
    const rec = tailnetNodes && typeof tailnetNodes === 'object' ? tailnetNodes[key] : null;
    if (!rec || rec.checked !== true || typeof rec.online !== 'boolean') {
      return { checked: false, online: null, seenHM: '', state: 'unchecked', tone: 'unknown', word: 'not checked' };
    }
    const seenHM = chinaHM(rec.last_seen);
    if (rec.online) {
      return { checked: true, online: true, seenHM, state: 'online', tone: 'ok', word: 'online' };
    }
    return {
      checked: true,
      online: false,
      seenHM,
      state: 'offline',
      tone: 'danger',
      word: seenHM ? `offline · seen ${seenHM}` : 'offline',
    };
  };

  const certDrawerWords = f => {
    if (f.level === 'PASS') return 'valid for at least 14 more days';
    return f.words;
  };

  const unavailableReasonWords = status => {
    if (status === 'stale') return 'om-monitor’s stored findings are stale (older than two sweep periods), so nothing is said about them.';
    if (status === 'malformed') return 'om-monitor’s stored findings were malformed, so nothing is said about them.';
    if (status === 'empty') return 'om-monitor’s stored findings contain no check results.';
    return 'om-monitor’s stored findings could not be read, so nothing is said about them.';
  };

  const partialReasonWords = mon => {
    if (mon.status === 'oversized') {
      return 'om-monitor’s stored findings exceeded the 16 KiB cap (incomplete), so coverage is partial.';
    }
    if (mon.omitted > 0) {
      const noun = mon.omitted === 1 ? 'finding was' : 'findings were';
      return `om-monitor’s stored findings are partial (${mon.omitted} ${noun} omitted or malformed).`;
    }
    return 'om-monitor’s stored findings are incomplete, so coverage is partial.';
  };

  const refreshControlMarkup = (readHM, { busy = false, label = 'Refresh', errorTag = '' } = {}) =>
    `<span>${C.esc(errorTag ? `${readHM} · ${errorTag}` : readHM)}</span><button type="button" class="btn sm" data-sys-refresh aria-label="Refresh: read again now"${busy ? ' disabled' : ''}>${C.ic('refresh', 'ic-xs')}<span>${C.esc(label)}</span></button>`;

  const monCardMarkup = f => {
    const resource = f.key.slice(0, f.key.indexOf('/'));
    const host = Object.hasOwn(MON_HOST, resource) ? MON_HOST[resource] : resource;
    const hasHint = Boolean(f.hint);
    const hasCmd = Boolean(f.command);
    return `<article class="wait-card" data-finding="${C.esc(f.key)}"><div class="wait-card-top"><span class="kind-inline t-m" data-level="${C.esc(f.level)}">${C.esc(`${f.level} · ${host}`)}</span><span class="wt-when" data-judged>${C.esc(f.judgedHM ? `judged ${f.judgedHM}` : '')}</span></div>
      <div class="wait-card-title">${C.esc(f.words)}</div>${hasHint ? `<div class="wait-card-meta">${C.esc(f.hint)}</div>` : ''}${hasCmd ? `<div class="part-cmd-box"><code class="part-cmd-code">${C.esc(f.command)}</code><button type="button" class="btn sm" data-copy-cmd="${C.esc(f.command)}" aria-label="${C.esc(`Copy command: ${f.command}`)}">${C.ic('copy', 'ic-xs')}<span>Copy command</span></button></div>` : ''}</article>`;
  };

  const monPanelMarkup = (mon, { loading = false, initialError = false, errorDetail = '', group = 'sysneeds' } = {}) => {
    if (loading) {
      return '<section class="panel" data-sys-needs data-needs-look="loading" data-findings-state="loading"><div class="empty inline"><b>Needs a look · loading…</b><span>Waiting for on-request monitor findings.</span></div></section>';
    }
    if (initialError) {
      return `<section class="panel" data-sys-needs data-needs-look="error" data-findings-state="error"><div class="empty inline"><span class="eg t-danger">${C.sg('danger')}</span><b>Needs a look · request failed</b><span>${C.esc(errorDetail || 'Could not load monitor findings. Press Refresh to try again.')}</span></div></section>`;
    }
    if (mon.status === 'oversized' || mon.incomplete) {
      return `<section class="panel" data-sys-needs data-needs-look="partial" data-findings-state="${C.esc(mon.status)}"><div class="empty inline"><span class="eg t-warn">${C.sg('warn')}</span><b>Needs a look · partial</b><span>${C.esc(partialReasonWords(mon))}</span></div></section>`;
    }
    if (!mon.available || mon.items.length === 0) {
      const state = !mon.available ? mon.status : 'empty';
      return `<section class="panel" data-sys-needs data-needs-look="not-collected" data-findings-state="${C.esc(state)}"><div class="empty inline"><span class="eg">${C.sg('unknown')}</span><b>Needs a look · not collected</b><span>${C.esc(unavailableReasonWords(state))}</span></div></section>`;
    }
    if (mon.lookItems.length === 0) {
      return `<section class="panel" data-sys-needs data-needs-look="clear" data-findings-state="clear"><div class="empty inline"><span class="eg t-ok">${C.sg('ok')}</span><b>Nothing needs a look</b><span>om-monitor’s sweep at ${C.esc(mon.sweepHM || '—')} found nothing to look at.</span></div></section>`;
    }
    return `<section class="wait-panel" data-d32-group="${C.esc(group)}" data-needs-look="${mon.lookItems.length}" data-sys-needs data-findings-state="attention" aria-label="Needs a look"><div class="panel-hd"><span class="hd-l"><span><i class="sg t-warn g-warn" aria-hidden="true"></i> Needs a look <span class="hd-n">${mon.lookItems.length}</span></span></span><span class="hd-r">${C.esc(`om-monitor · last sweep ${mon.sweepHM || '—'}`)}</span></div>
      <div class="wait-scroll">${mon.lookItems.map(monCardMarkup).join('')}</div></section>`;
  };

  const machineFindingsMarkup = (mon, { loading = false, initialError = false } = {}) => {
    if (loading || initialError) return '';
    if (mon.status === 'oversized' || mon.incomplete) {
      return `<section class="panel" data-disk-warnings data-needs-look="partial" data-findings-state="${C.esc(mon.status)}"><div class="empty inline"><span class="eg t-warn">${C.sg('warn')}</span><b>Machine findings · partial</b><span>${C.esc(partialReasonWords(mon))}</span></div></section>`;
    }
    if (!mon.available) {
      return `<section class="panel" data-disk-warnings data-needs-look="not-collected" data-findings-state="${C.esc(mon.status)}"><div class="empty inline"><span class="eg">${C.sg('unknown')}</span><b>Machine findings · not collected</b><span>${C.esc(unavailableReasonWords(mon.status))}</span></div></section>`;
    }
    if (mon.machineLookItems.length === 0) return '';
    return `<section class="wait-panel" data-d32-group="mdisk" data-needs-look="${mon.machineLookItems.length}" data-disk-warnings data-findings-state="attention" aria-label="Needs a look"><div class="panel-hd"><span class="hd-l"><span><i class="sg t-warn g-warn" aria-hidden="true"></i> Needs a look <span class="hd-n">${mon.machineLookItems.length}</span></span></span><span class="hd-r">${C.esc(`om-monitor · last sweep ${mon.sweepHM || '—'}`)}</span></div>
      <div class="wait-scroll">${mon.machineLookItems.map(monCardMarkup).join('')}</div></section>`;
  };

  const formatDiskForecast = (storage, mount) => {
    if (!storage || !storage.present) return null;
    if (!storage.available) {
      const text = storage.status === 'stale' ? 'forecast stale' : 'forecast not collected';
      return { text, warn: false, state: storage.status };
    }
    const fc = storage.diskForecast[mount];
    if (!fc || fc.status === 'unavailable') return { text: 'forecast not collected', warn: false, state: 'unavailable' };
    if (fc.status === 'part_of_root' || fc.status === 'shared_mount') {
      return { text: `shares ${fc.aliasOf || '/'}`, warn: false, state: fc.status };
    }
    if (fc.status === 'insufficient_history') {
      return { text: 'forecast needs 1 h of sweeps', warn: false, state: 'insufficient_history' };
    }
    if (fc.status === 'steady') {
      return { text: 'steady · no growth', warn: false, state: 'steady' };
    }
    if (fc.status === 'warn' || fc.status === 'ok') {
      const days = fc.daysToFull;
      let label;
      if (days !== null && days < 1) {
        label = 'full in under 1 day';
      } else {
        const rounded = Math.max(1, Math.round(days || 0));
        label = `full in about ${rounded} ${rounded === 1 ? 'day' : 'days'}`;
      }
      return { text: fc.status === 'warn' ? `! ${label}` : label, warn: fc.status === 'warn', state: fc.status };
    }
    return { text: 'forecast not collected', warn: false, state: 'unavailable' };
  };

  const memReasonText = reason => {
    if (reason === 'dir_cap') return 'cgroup cap reached';
    if (reason === 'depth_cap') return 'depth cap reached';
    if (reason === 'time_cap') return 'time cap reached';
    if (reason === 'proc_cap') return 'process cap reached';
    if (reason === 'group_cap') return 'group cap reached';
    if (reason === 'unreadable' || reason === 'unreadable_procs') return 'some entries unreadable';
    return reason || 'partial';
  };

  const memBreakdownMarkup = (memServices, memTools, { loading = false, initialError = false, tab = 'services', showAll = false } = {}) => {
    if (loading || initialError) return '';
    const hasServices = Boolean(memServices && memServices.present);
    const hasTools = Boolean(memTools && memTools.present);
    if (!hasServices && !hasTools) return '';

    const activeTab = tab === 'tools' ? 'tools' : 'services';
    const cur = activeTab === 'tools' ? memTools : memServices;
    const title = activeTab === 'services' ? 'Memory by service' : 'Memory by tool';
    const segHtml = `<span class="seg sm" role="radiogroup" aria-label="Group memory by"><button type="button" role="radio" aria-checked="${activeTab === 'services' ? 'true' : 'false'}" data-mem-tab-btn="services"><i class="ck" aria-hidden="true">✓</i>Services</button><button type="button" role="radio" aria-checked="${activeTab === 'tools' ? 'true' : 'false'}" data-mem-tab-btn="tools"><i class="ck" aria-hidden="true">✓</i>Tools</button></span>`;

    if (!cur || !cur.present || !cur.available) {
      const st = cur ? cur.status : 'unavailable';
      const stWord = st === 'stale' ? 'stale' : 'not collected';
      let detail;
      if (activeTab === 'services') {
        if (st === 'stale') {
          detail = 'om-monitor’s stored cgroup memory summary is stale, so nothing is said about per-service memory.';
        } else if (st === 'oversized') {
          detail = 'om-monitor’s stored summary exceeded its size cap, so per-service memory is unavailable.';
        } else {
          detail = 'om-monitor’s cgroup v2 memory summary could not be read.';
        }
      } else if (st === 'stale') {
        detail = 'om-monitor’s stored process memory summary is stale, so nothing is said about per-tool memory.';
      } else if (st === 'oversized') {
        detail = 'om-monitor’s stored summary exceeded its size cap, so per-tool memory is unavailable.';
      } else {
        detail = 'om-monitor’s process memory summary could not be read.';
      }
      return `<section class="panel" data-mem-box data-mem-tab="${activeTab}" data-mem-state="${C.esc(st)}"><div class="panel-hd"><span class="hd-l">${C.esc(title)}</span><span class="hd-r">${segHtml}</span></div>
        <div class="empty inline"><span class="eg">${C.sg('unknown')}</span><b>${C.esc(`${title} · ${stWord}`)}</b><span>${C.esc(detail)}</span></div></section>`;
    }

    const items = cur.items || [];
    if (items.length === 0) {
      const emptyMsg = activeTab === 'services'
        ? 'No non-zero cgroup memory readings were reported.'
        : 'No non-zero process RSS readings were recorded in the last sweep.';
      return `<section class="panel" data-mem-box data-mem-tab="${activeTab}" data-mem-state="empty"><div class="panel-hd"><span class="hd-l">${C.esc(title)}</span><span class="hd-r">${segHtml}</span></div>
        <div class="empty inline"><b>No memory readings</b><span>${C.esc(emptyMsg)}</span></div></section>`;
    }

    const visible = showAll ? items : items.slice(0, 8);
    const maxBytes = Math.max(1, items[0].bytes);
    const rowHtml = (label, bytes) => {
      const pct = Math.max(1, Math.min(100, Math.round((bytes / maxBytes) * 100)));
      return `<div class="mem-row" data-mem-row><span class="mn">${C.esc(label)}</span><div class="mem-bar-track" aria-hidden="true"><div class="mem-bar-fill" style="width:${pct}%"></div></div><span class="mv">${C.esc(fmtBytesCompact(bytes))}</span></div>`;
    };
    const otherLabel = () => {
      if (cur.otherOverflow) {
        if (cur.otherCount > 0) return `Other (${cur.otherCount}+)`;
        if (cur.otherProcs > 0) return `Other (${cur.otherProcs} ${cur.otherProcs === 1 ? 'proc' : 'procs'})`;
        return 'Other (overflow)';
      }
      if (cur.otherCount > 0) return `Other (${cur.otherCount})`;
      if (cur.otherProcs > 0) return `Other (${cur.otherProcs} ${cur.otherProcs === 1 ? 'proc' : 'procs'})`;
      return 'Other';
    };
    const rowsMarkup = visible.map(it => {
      const label = activeTab === 'tools' && it.procs && it.procs > 1 ? `${it.name} (${it.procs})` : it.name;
      return rowHtml(label, it.bytes);
    }).join('')
      + ((showAll || items.length <= 8) && cur.otherBytes > 0 ? rowHtml(otherLabel(), cur.otherBytes) : '');

    const reasonList = (cur.reasons && cur.reasons.length) ? cur.reasons : (cur.partial && cur.reason ? [cur.reason] : []);
    const partialNote = cur.partial ? ` · partial (${reasonList.map(memReasonText).join(', ')})` : '';
    const cadenceMin = Math.max(1, Math.round((cur.cadenceS || 300) / 60));
    const cadenceHead = `every ${cadenceMin} min · om-monitor${cur.sampledHM ? ` ${cur.sampledHM}` : ''}`;
    const cadenceTxt = activeTab === 'services'
      ? `${cadenceHead} · independent cgroup totals · top ${visible.length}${cur.totalGroups > visible.length ? ` of ${cur.totalGroups}` : ''}${partialNote}`
      : `${cadenceHead} · summed RSS (shared pages may overlap)${partialNote}`;
    const moreBtn = items.length > 8
      ? `<button type="button" class="btn sm" data-mem-more aria-expanded="${showAll ? 'true' : 'false'}">${C.esc(showAll ? 'Show top 8' : `Show ${items.length - 8} more`)}</button>`
      : '';

    return `<section class="panel" data-mem-box data-mem-tab="${activeTab}" data-mem-state="${C.esc(cur.status)}"><div class="panel-hd"><span class="hd-l">${C.esc(title)}</span><span class="hd-r">${cur.partial ? C.st('info', 'partial') : ''}${segHtml}</span></div>
      <div class="panel-body">${rowsMarkup}<div class="panel-foot flush"><span data-mem-cadence>${C.esc(cadenceTxt)}</span>${moreBtn}</div></div></section>`;
  };

  const spaceScanReasonText = reason => {
    if (reason === 'time_cap') return 'time cap reached';
    if (reason === 'entry_cap') return 'entry cap reached';
    if (reason === 'depth_cap') return 'depth cap reached';
    if (reason === 'inode_dedupe_cap') return 'hardlink dedupe cap reached';
    if (reason === 'unreadable_entries') return 'some entries unreadable';
    return reason || 'partial';
  };

  const spaceScanMarkup = (storage, { loading = false, initialError = false, showAllFiles = false, activeMount = null, drillKey = null } = {}) => {
    if (loading || initialError || !storage || !storage.present) return '';
    if (!storage.available) {
      const stWord = storage.status === 'stale' ? 'stale' : 'not collected';
      const detail = storage.status === 'stale'
        ? 'om-monitor’s stored storage summary is stale, so nothing is said about folder or file sizes.'
        : 'om-monitor’s stored storage summary could not be read, so nothing is said about folder or file sizes.';
      return `<section class="panel" data-space-scan data-space-state="${C.esc(storage.status)}"><div class="empty inline"><span class="eg">${C.sg('unknown')}</span><b>Where the space goes · ${C.esc(stWord)}</b><span>${C.esc(detail)}</span></div></section>`;
    }
    const scan = storage.spaceScan;
    if (!scan || !scan.available) {
      const st = scan ? scan.status : 'unavailable';
      const reason = scan ? scan.reason : 'missing';
      if (st === 'pending') {
        const win = scan.nextWindow || '03:00–06:00 China time';
        return `<section class="panel" data-space-scan data-space-state="pending"><div class="empty inline"><span class="eg">${C.sg('unknown')}</span><b>Where the space goes · awaiting nightly scan</b><span>Runs once a day during off-peak hours (${C.esc(win)}) inside om-monitor.</span></div></section>`;
      }
      if (st === 'stale') {
        const when = scan.scannedHM ? ` (scanned ${scan.scannedHM})` : '';
        return `<section class="panel" data-space-scan data-space-state="stale"><div class="empty inline"><span class="eg t-warn">${C.sg('warn')}</span><b>Where the space goes · stale</b><span>The last daily scan${C.esc(when)} is older than 36 hours; waiting for the next off-peak scan.</span></div></section>`;
      }
      if (reason === 'filesystem_changed') {
        return `<section class="panel" data-space-scan data-space-state="filesystem-changed"><div class="empty inline"><span class="eg t-warn">${C.sg('warn')}</span><b>Where the space goes · rescan needed</b><span>The filesystem or boot identity changed since the last daily scan; waiting for the next off-peak scan.</span></div></section>`;
      }
      return `<section class="panel" data-space-scan data-space-state="${C.esc(st)}"><div class="empty inline"><span class="eg">${C.sg('unknown')}</span><b>Where the space goes · not collected</b><span>The daily space scan is unavailable (${C.esc(reason || st)}).</span></div></section>`;
    }

    // Resolve distinct mounts if multi-mount data is present.
    const availableMounts = ['/home', '/', '/boot'].filter(m => scan.mounts && scan.mounts[m] && scan.mounts[m].available);
    const sharedNotes = ['/home', '/', '/boot']
      .filter(m => scan.mounts && scan.mounts[m] && (scan.mounts[m].status === 'part_of_root' || scan.mounts[m].status === 'shared_mount'))
      .map(m => `${m} shares ${scan.mounts[m].aliasOf || '/'}`);
    const selectedMount = availableMounts.includes(activeMount)
      ? activeMount
      : (availableMounts.length ? availableMounts[0] : scan.mount);
    const cur = (scan.mounts && scan.mounts[selectedMount] && scan.mounts[selectedMount].available)
      ? scan.mounts[selectedMount]
      : scan;

    const scannedTxt = scan.scannedHM ? `scanned ${scan.scannedHM}` : 'daily scan';
    const mountNote = cur.scope || (scan.partOfRoot && selectedMount === '/' ? '/ (shared with /home · owner-readable)' : `${selectedMount} (owner-readable)`);
    const mountTabsHtml = availableMounts.length > 1
      ? `<span class="seg sm" role="radiogroup" aria-label="Select disk mount">${availableMounts.map(m => `<button type="button" role="radio" aria-checked="${m === selectedMount ? 'true' : 'false'}" data-space-mount="${C.esc(m)}"><i class="ck" aria-hidden="true">✓</i>${C.esc(m)}</button>`).join('')}</span>`
      : '';

    const folders = cur.folders || [];
    const extraStoredBytes = cur.otherFoldersBytes || 0;
    const extraStoredCount = cur.otherFoldersCount || 0;
    const maxTopDirect = (folders.length > 5 || extraStoredBytes > 0) ? 4 : 5;
    const visibleTop = folders.slice(0, maxTopDirect);
    const overflowFolders = folders.slice(maxTopDirect);
    const remainderBytes = overflowFolders.reduce((acc, f) => acc + f.bytes, 0) + extraStoredBytes;
    const remainderCount = overflowFolders.length + extraStoredCount;

    const drilledFolder = drillKey && drillKey !== '__other__'
      ? folders.find(f => f.label === drillKey) || null
      : null;
    const isOtherDrill = drillKey === '__other__' && remainderBytes > 0;

    let tmapBody;
    let drillHint = '';
    if (folders.length === 0 && extraStoredBytes <= 0) {
      tmapBody = '<div class="empty inline"><b>No folders recorded</b><span>No non-empty owner-readable folders were found within the scan bounds.</span></div>';
      drillHint = '';
    } else if (isOtherDrill) {
      drillHint = 'Remaining top-level folders outside the largest blocks.';
      const items = overflowFolders.slice();
      if (extraStoredBytes > 0) {
        items.push({
          label: 'Additional smaller folders',
          path: `${extraStoredCount} more beyond top ${folders.length}`,
          bytes: extraStoredBytes,
          collapsed: true,
        });
      }
      const primary = items[0];
      const rest = items.slice(1);
      const restTotal = rest.reduce((acc, f) => acc + Math.max(1, f.bytes), 0);
      const blk = f => `<div class="tmap-blk is-zoom" data-space-child="${C.esc(f.label)}" style="flex:${Math.max(1, f.bytes)}"><span><b>${C.esc(f.label)}</b><small>${C.esc(f.path)}</small></span><span class="tz">${C.esc(fmtBytesCompact(f.bytes))}</span></div>`;
      tmapBody = `<div class="panel-foot flush" data-tmap-drill-bar><button type="button" class="btn sm" data-tmap-back aria-label="Back to all folders on ${C.esc(selectedMount)}">← All folders</button><span><b>Other folders</b> · ${C.esc(fmtBytesCompact(remainderBytes))} (${remainderCount} ${remainderCount === 1 ? 'folder' : 'folders'})</span></div>`
        + (primary
          ? `<div class="tmap zoomed" data-tmap-root data-tmap-level="2">${blk(primary)}${rest.length ? `<div class="tmap-col" style="flex:${Math.max(1, restTotal)}">${rest.map(blk).join('')}</div>` : ''}</div>`
          : `<div class="empty inline"><b>Other folders · ${C.esc(fmtBytesCompact(remainderBytes))}</b><span>${C.esc(`${remainderCount} smaller folders aggregated beyond top ${folders.length}.`)}</span></div>`);
    } else if (drilledFolder) {
      const ch = drilledFolder.children || [];
      const maxChildDirect = (ch.length > 5 || drilledFolder.otherBytes > 0) ? 4 : 5;
      const visibleChildren = ch.slice(0, maxChildDirect);
      const overflowChildren = ch.slice(maxChildDirect);
      const childRemBytes = overflowChildren.reduce((acc, c) => acc + c.bytes, 0) + (drilledFolder.otherBytes || 0);
      const childBlocks = visibleChildren.map(c => {
        const subHint = (c.children && c.children.length)
          ? c.children.slice(0, 3).map(g => `${g.label} (${fmtBytesCompact(g.bytes)})`).join(', ')
          : c.path;
        return { label: c.label, sub: subHint, bytes: c.bytes };
      });
      if (childRemBytes > 0) {
        const remSub = overflowChildren.length > 0
          ? `${overflowChildren.length} more subfolders + direct files`
          : 'direct files and smaller subfolders';
        childBlocks.push({ label: `Other in ${drilledFolder.label}`, sub: remSub, bytes: childRemBytes });
      }
      drillHint = drilledFolder.collapsed
        ? 'Aggregated as one total per D27 (Orca and agent caches).'
        : 'Level 2 breakdown (grouped up to depth 3). Press Escape or Back to return.';
      const bar = `<div class="panel-foot flush" data-tmap-drill-bar><button type="button" class="btn sm" data-tmap-back aria-label="Back to all folders on ${C.esc(selectedMount)}">← All folders</button><span><b>${C.esc(drilledFolder.label)}</b> · ${C.esc(fmtBytesCompact(drilledFolder.bytes))}</span></div>`;
      if (drilledFolder.collapsed || childBlocks.length === 0) {
        const msg = drilledFolder.collapsed
          ? 'Shown as a single aggregated cache total (D27).'
          : 'Space in this folder is held by direct files (no larger subfolders recorded).';
        tmapBody = `${bar}<div class="empty inline" data-tmap-level="2"><b>${C.esc(drilledFolder.label)} · ${C.esc(fmtBytesCompact(drilledFolder.bytes))}</b><span>${C.esc(msg)}</span></div>`;
      } else {
        const primary = childBlocks[0];
        const rest = childBlocks.slice(1);
        const restTotal = rest.reduce((acc, c) => acc + Math.max(1, c.bytes), 0);
        const cBlk = c => `<div class="tmap-blk is-zoom" data-space-child="${C.esc(c.label)}" style="flex:${Math.max(1, c.bytes)}"><span><b>${C.esc(c.label)}</b><small>${C.esc(c.sub)}</small></span><span class="tz">${C.esc(fmtBytesCompact(c.bytes))}</span></div>`;
        tmapBody = `${bar}<div class="tmap zoomed" data-tmap-root data-tmap-level="2">${cBlk(primary)}${rest.length ? `<div class="tmap-col" style="flex:${Math.max(1, restTotal)}">${rest.map(cBlk).join('')}</div>` : ''}</div>`;
      }
    } else {
      const blocks = visibleTop.map(f => ({
        key: f.label,
        label: f.label,
        sub: f.collapsed
          ? 'one total'
          : (f.children && f.children.length ? `${f.children.length} ${f.children.length === 1 ? 'subfolder' : 'subfolders'}` : f.path),
        bytes: f.bytes,
      }));
      if (remainderBytes > 0) {
        blocks.push({
          key: '__other__',
          label: 'Other folders',
          sub: `${remainderCount} more ${remainderCount === 1 ? 'folder' : 'folders'}`,
          bytes: remainderBytes,
        });
      }
      const primary = blocks[0];
      const rest = blocks.slice(1);
      const restTotal = rest.reduce((acc, f) => acc + Math.max(1, f.bytes), 0);
      const blk = f => `<button type="button" class="tmap-blk" data-space-folder="${C.esc(f.label)}" data-tmap-zoom="${C.esc(f.key)}" aria-label="${C.esc(`${f.label}: ${fmtBytesCompact(f.bytes)}. Tap to look inside`)}" style="flex:${Math.max(1, f.bytes)}"><span><b>${C.esc(f.label)}</b><small>${C.esc(f.sub)}</small></span><span class="tz">${C.esc(fmtBytesCompact(f.bytes))}</span></button>`;
      tmapBody = `<div class="tmap" data-tmap-root data-tmap-level="1">${blk(primary)}${rest.length ? `<div class="tmap-col" style="flex:${Math.max(1, restTotal)}">${rest.map(blk).join('')}</div>` : ''}</div>`;
    }

    const noteParts = ['Grouped to depth 3', 'allocated blocks', 'same filesystem only'];
    if (cur.skippedPodman) noteParts.push('Podman storage skipped');
    if (cur.skippedVirtual) noteParts.push('/proc /sys /dev /run skipped');
    if (cur.unreadableEntries > 0) noteParts.push(`${cur.unreadableEntries} unreadable skipped`);
    if (sharedNotes.length) noteParts.push(sharedNotes.join(', '));
    const reasonList = (cur.reasons && cur.reasons.length) ? cur.reasons : (cur.partial && cur.reason ? [cur.reason] : []);
    if (cur.partial) noteParts.push(`partial (${reasonList.map(spaceScanReasonText).join(', ')})`);
    if (drillHint) noteParts.push(drillHint);

    const leftPanel = `<section class="panel" data-space-scan data-space-state="${C.esc(cur.status)}" data-space-active-mount="${C.esc(selectedMount)}" data-tmap-box><div class="panel-hd"><span class="hd-l">Where the space goes <span class="hd-n">${C.esc(mountNote)}</span></span><span class="hd-r">${mountTabsHtml}${cur.partial ? C.st('info', 'partial scan') : ''}<span>${C.esc(`${scannedTxt} · daily off-peak`)}</span></span></div>
      <div class="panel-body">${tmapBody}<span class="kit-note">${C.esc(noteParts.join(' · '))}</span></div></section>`;

    const files = cur.files || [];
    const shownFiles = showAllFiles ? files : files.slice(0, 5);
    const filesBody = files.length === 0
      ? '<div class="empty inline"><b>No files recorded</b><span>No owner-readable files were recorded within the scan bounds.</span></div>'
      : `<div class="tbl-wrap"><table class="tbl"><thead><tr><th scope="col">File</th><th scope="col" class="num">Size</th></tr></thead><tbody>${shownFiles.map(f => `<tr><th scope="row">${C.esc(f.path)}</th><td class="num hi">${C.esc(fmtBytesCompact(f.bytes))}</td></tr>`).join('')}</tbody></table></div>${files.length > 5 ? `<div class="panel-foot"><span>${C.esc(`Showing ${shownFiles.length} of ${files.length}`)}</span><button type="button" class="btn sm" data-space-files-toggle aria-expanded="${showAllFiles ? 'true' : 'false'}">${C.esc(showAllFiles ? 'Show top 5' : `Show all ${files.length}`)}</button></div>` : ''}`;
    const filesScope = selectedMount === '/home' ? '~' : selectedMount;
    const rightPanel = `<section class="panel" data-biggest-files><div class="panel-hd"><span class="hd-l">Biggest files <span class="hd-n">${C.esc(filesScope)}</span></span><span class="hd-r">${C.esc(scannedTxt)}</span></div>${filesBody}</section>`;

    return `<div class="pair-row wide-left" data-check-pair="machtree">${leftPanel}${rightPanel}</div>`;
  };

  const EDGE_READING_OLD_S = 3600;

  const parseEpochSec = v => {
    if (typeof v === 'number' && Number.isFinite(v) && v > 0) return v > 1e11 ? v / 1000 : v;
    if (typeof v === 'string' && v.trim()) {
      const parsed = Date.parse(v);
      return Number.isFinite(parsed) && parsed > 0 ? parsed / 1000 : null;
    }
    return null;
  };

  const formatReadingAge = ageS => {
    if (ageS === null || ageS < EDGE_READING_OLD_S) return '';
    if (ageS < 86400) return `${Math.floor(ageS / 3600)} h ago`;
    return `${Math.floor(ageS / 86400)} d ago`;
  };

  const extractSystemModel = (data, { suppressWorking = false } = {}) => {
    const d = data && typeof data === 'object' ? data : {};
    const snapshotHM = chinaHM(d.snapshot_at) || '—';
    const snapshotEpoch = parseEpochSec(d.snapshot_at);
    const tailnetNodes = d.tailnet && d.tailnet.checked === true && d.tailnet.nodes ? d.tailnet.nodes : {};
    const releases = d.releases && typeof d.releases === 'object' ? d.releases : {};
    const agents = d.agents && typeof d.agents === 'object' ? d.agents : {};
    const prev = extractPreviews(d.previews);
    const mem = computeMemory(d.memory);
    const mon = extractMonitor(d.monitor_findings);

    const nodesInfo = Object.fromEntries(Object.keys(NODE_LABELS).map(key => [key, nodeStatusInfo(tailnetNodes, key)]));
    const devRelease = safeText(releases.dev, 40, '');
    const orcaVersion = safeText(releases.orca, 40, '');
    const edgeRelease = safeText(releases.edge, 40, '');
    const edgeAt = edgeRelease ? parseEpochSec(releases.edge_at) : null;
    const edgeAgeS = edgeRelease && edgeAt !== null && snapshotEpoch !== null && snapshotEpoch >= edgeAt
      ? snapshotEpoch - edgeAt
      : null;
    const edgeAgeText = formatReadingAge(edgeAgeS);
    const working = !suppressWorking && agents.available === true
      && Number.isSafeInteger(agents.working) && agents.working >= 0
      ? agents.working
      : null;

    // Reboot state on the dev host from om-monitor when complete & fresh.
    const devRebootItem = mon.complete ? mon.byKey['dev/reboot-pending'] || null : null;
    let devReboot = 'not collected';
    if (devRebootItem) {
      if (devRebootItem.level === 'PASS') devReboot = 'none';
      else if (devRebootItem.level === 'INFO') devReboot = 'pending';
      else devReboot = 'unknown';
    } else if (mon.incomplete || mon.status === 'oversized') {
      devReboot = 'partial';
    }

    // Node counts summary matching v3.2.4 Network header.
    const allNodes = Object.values(nodesInfo);
    const nOff = allNodes.filter(n => n.state === 'offline').length;
    const nUn = allNodes.filter(n => n.state === 'unchecked').length;
    const nOn = allNodes.length - nOff - nUn;
    const nodesN = `${nOn} online${nOff ? ` · ${nOff} offline` : ''}${nUn ? ` · ${nUn} not checked` : ''}`;

    const certItem = mon.complete ? mon.byKey['edge/certificate'] || null : null;

    return {
      snapshotHM, nodesInfo, nodesN,
      devRelease, orcaVersion, edgeRelease, edgeAgeText,
      working, prev, mem, mon, devReboot, certItem,
    };
  };

  // ---- Live Tailscale link latency rendering (#856 D63, real readings only, zero demo values) ----
  const fmtLatencyMs = v => {
    if (typeof v !== 'number' || !Number.isFinite(v) || v < 0) return null;
    if (v >= 10 || Number.isInteger(v)) return String(Math.round(v));
    return v.toFixed(1).replace(/\.0$/, '');
  };

  const latencyReasonWords = reason => {
    const r = safeText(reason, 64, '').toLowerCase();
    if (r === 'permission_denied' || r === 'http_401' || r === 'http_403') return 'Tailscale daemon refused probe';
    if (r === 'daemon_unavailable') return 'Tailscale daemon unavailable';
    if (r === 'collector_unavailable') return 'Live collector unavailable';
    if (r === 'not_running') return 'Tailscale is not running';
    if (r === 'peer_not_found') return 'Peer not found on tailnet';
    if (r === 'no_tailscale_ip') return 'No validated tailnet address';
    if (r === 'malformed_response' || r === 'oversized_response') return 'Malformed probe response';
    if (r === 'timeout' || r === 'ping_error' || r === 'backoff') return 'No reply from peer';
    return r ? `Unavailable (${r})` : 'Unavailable';
  };

  const computeLinkStats = samples => {
    const arr = Array.isArray(samples) ? samples.slice(-LAT_WIN) : [];
    const vals = arr.filter(x => typeof x === 'number' && Number.isFinite(x) && x >= 0).sort((a, b) => a - b);
    const n = arr.length;
    const lost = n - vals.length;
    const q = p => (vals.length ? vals[Math.min(vals.length - 1, Math.max(0, Math.ceil(p * vals.length) - 1))] : null);
    return { median: q(0.5), p95: q(0.95), worst: vals.length ? vals[vals.length - 1] : null, lost, n };
  };

  const linkScaleMax = (samples, mini) => {
    const arr = Array.isArray(samples) ? samples.slice(-LAT_WIN) : [];
    let peak = 0;
    for (const v of arr) {
      if (typeof v === 'number' && Number.isFinite(v) && v > peak) peak = v;
    }
    if (mini) return Math.max(40, Math.ceil((peak * 1.25) / 10) * 10);
    return Math.max(LAT_YMIN, Math.ceil(peak / 50) * 50);
  };

  const linkGraphPath = (samples, maxVal, slots) => {
    const arr = Array.isArray(samples) ? samples.slice(-slots) : [];
    const offset = slots - arr.length;
    let d = '';
    let pen = false;
    for (let i = 0; i < arr.length; i++) {
      const v = arr[i];
      if (typeof v !== 'number' || !Number.isFinite(v)) {
        pen = false;
        continue;
      }
      const x = (offset + i) * 2;
      const y = +(100 - (Math.min(v, maxVal) / maxVal) * 100).toFixed(1);
      if (pen) {
        d += `L${x} ${y}`;
      } else {
        const nextV = arr[i + 1];
        const nextValid = typeof nextV === 'number' && Number.isFinite(nextV);
        d += nextValid ? `M${x} ${y}` : `M${(x - 0.6).toFixed(1)} ${y}H${(x + 0.6).toFixed(1)}`;
      }
      pen = true;
    }
    return d;
  };

  const linkLostPath = (samples, slots) => {
    const arr = Array.isArray(samples) ? samples.slice(-slots) : [];
    const offset = slots - arr.length;
    let d = '';
    for (let i = 0; i < arr.length; i++) {
      if (arr[i] === null) d += `M${(offset + i) * 2} 100V86`;
    }
    return d;
  };

  const describeLinkNow = (link, daemonStatus, daemonReason) => {
    const st = link ? link.state : 'unavailable';
    const reason = (link && link.reason) || daemonReason || '';
    if (daemonStatus === 'unavailable' || st === 'unavailable') {
      return {
        state: 'unavailable',
        tone: 'unknown',
        g: 'unknown',
        big: 'unavailable',
        unit: '',
        text: 'unavailable',
        note: latencyReasonWords(reason),
      };
    }
    const lastOkHM = chinaHM(link.lastOkAt);
    const curTxt = fmtLatencyMs(link.currentMs);
    const lastTxt = fmtLatencyMs(link.lastOkMs);
    if (st === 'offline') {
      return {
        state: 'offline',
        tone: 'danger',
        g: 'danger',
        big: 'offline',
        unit: '',
        text: 'offline',
        note: lastOkHM ? `no answer since ${lastOkHM}` : 'no answer in the last 5 minutes',
      };
    }
    if (st === 'stale') {
      const num = lastTxt || curTxt;
      const text = num ? (lastOkHM ? `last ${num} ms · ${lastOkHM}` : `last ${num} ms`) : 'stale';
      return {
        state: 'stale',
        tone: 'stale',
        g: 'neutral',
        big: num ? `last ${num}` : 'stale',
        unit: num ? 'ms' : '',
        text,
        note: 'no new value for 15 s',
      };
    }
    if (curTxt === null) {
      return {
        state: 'live',
        tone: 'danger',
        g: 'danger',
        big: lastTxt || 'no reply',
        unit: lastTxt ? 'ms' : '',
        text: 'no reply',
        note: 'one reply lost',
      };
    }
    if (st === 'warning' || link.currentMs > LAT_WARN_MS) {
      return {
        state: 'warning',
        tone: 'warn',
        g: 'warn',
        big: curTxt,
        unit: 'ms',
        text: `${curTxt} ms`,
        note: `above ${LAT_WARN_MS} ms`,
      };
    }
    return {
      state: 'live',
      tone: 'ok',
      g: 'ok',
      big: curTxt,
      unit: 'ms',
      text: `${curTxt} ms`,
      note: 'round trip, every 2 s',
    };
  };

  const linkNowMarkup = now =>
    `<span class="lat-now t-${C.esc(now.tone)}" data-lat-now>${C.sgPlain(now.g)}<b>${C.esc(now.big)}</b>${now.unit ? `<small>${C.esc(now.unit)}</small>` : ''}</span>`;

  const linkSvgMarkup = (samples, maxVal, slots) =>
    `<svg viewBox="0 0 ${slots * 2} 100" preserveAspectRatio="none" aria-hidden="true" focusable="false" data-lat-svg><path class="lat-line" data-lat-line d="${linkGraphPath(samples, maxVal, slots)}"/><path class="lat-lost" data-lat-lost d="${linkLostPath(samples, slots)}"/></svg>`;

  const linkPlotAriaLabel = (name, stats, now) => {
    if (now.state === 'unavailable') return `${name}: ${now.note}.`;
    const summary = stats.median === null
      ? 'no answers'
      : `median ${fmtLatencyMs(stats.median)} ms, 95th percentile ${fmtLatencyMs(stats.p95)} ms, worst ${fmtLatencyMs(stats.worst)} ms`;
    return `${name} ${now.text}. Last 5 minutes: ${summary}, ${stats.lost} of ${stats.n} replies lost.`;
  };

  const linkChipMarkup = (key, latency, { num = false, cls = '', style = '' } = {}) => {
    const meta = LINK_META[key];
    const link = latency && latency.links ? latency.links[key] : null;
    if (!meta || !link) return '';
    const now = describeLinkNow(link, latency.status, latency.reason);
    const maxVal = linkScaleMax(link.samples, true);
    const fullCls = `lat-chip${num ? ' num' : ''}${cls ? ' ' + cls : ''}`;
    return `<span class="${C.esc(fullCls)}" data-lat data-lat-link="${C.esc(key)}" data-lat-mini data-state="${C.esc(now.state)}" data-max="${maxVal}"${style ? ` style="${C.esc(style)}"` : ''} role="img" aria-label="${C.esc(`${meta.name} ${now.text}`)}">${linkNowMarkup(now)}${num ? '' : `<span class="lat-mini">${linkSvgMarkup(link.samples, maxVal, LAT_WIN)}</span>`}</span>`;
  };

  const linkMeterMarkup = (key, latency) => {
    const meta = LINK_META[key];
    const link = latency && latency.links ? latency.links[key] : null;
    if (!meta || !link) return '';
    const now = describeLinkNow(link, latency.status, latency.reason);
    const stats = computeLinkStats(link.samples);
    const maxVal = linkScaleMax(link.samples, false);
    const wy = ((LAT_WARN_MS / maxVal) * 100).toFixed(2);
    const statCell = (k, v) => {
      const txt = v === null ? 'none' : `${fmtLatencyMs(v)} ms`;
      return `<div><dt>${C.esc(k)}</dt><dd data-lat-${k}>${C.esc(txt)}</dd></div>`;
    };
    return `<section class="lat" data-lat data-lat-link="${C.esc(key)}" data-state="${C.esc(now.state)}" data-max="${maxVal}" aria-label="${C.esc(`Latency, ${meta.name}`)}">
      <div class="lat-head"><span class="lat-name">${C.esc(meta.name)}</span>${linkNowMarkup(now)}<span class="lat-note" data-lat-note>${C.esc(now.state === 'stale' ? now.text : now.note)}</span></div>
      <div class="lat-plot" role="img" aria-label="${C.esc(linkPlotAriaLabel(meta.name, stats, now))}" data-lat-plot>
        <div class="lat-y" aria-hidden="true"><span style="bottom:100%" data-lat-ymax>${maxVal}</span><span style="bottom:${wy}%" data-lat-ywarn>${LAT_WARN_MS}</span><span style="bottom:0">0</span></div>
        <div class="lat-area"><i class="lat-grid" style="bottom:100%"></i><i class="lat-grid" style="bottom:50%"></i>${linkSvgMarkup(link.samples, maxVal, LAT_WIN)}<i class="lat-warn" data-lat-warn style="bottom:${wy}%"><span>! ${LAT_WARN_MS} ms</span></i></div>
        <div class="lat-x" aria-hidden="true"><span>5 min ago</span><span>one sample every 2 s</span><span>now</span></div>
      </div>
      <dl class="lat-stats">${statCell('median', stats.median)}${statCell('p95', stats.p95)}${statCell('worst', stats.worst)}<div><dt>lost</dt><dd data-lat-lostn>${C.esc(`${stats.lost} of ${stats.n}`)}</dd></div></dl>
    </section>`;
  };

  const createEmptyLatencyState = () => {
    const links = Object.create(null);
    for (const key of LINK_ORDER) {
      links[key] = {
        key,
        state: 'unavailable',
        currentMs: null,
        lastOkMs: null,
        lastOkAt: null,
        reason: '',
        samples: [],
      };
    }
    return { status: 'unavailable', reason: '', ts: null, links };
  };

  const applyLatencySnapshot = (cur, doc) => {
    if (!doc || typeof doc !== 'object' || !doc.links || typeof doc.links !== 'object') return cur;
    const next = cur || createEmptyLatencyState();
    next.status = safeText(doc.status, 32, 'unavailable').toLowerCase();
    next.reason = safeText(doc.reason, 64, '').toLowerCase();
    next.ts = safeNum(doc.ts, null);
    for (const key of LINK_ORDER) {
      const raw = doc.links[key];
      if (!raw || typeof raw !== 'object') continue;
      const samples = Array.isArray(raw.samples)
        ? raw.samples.slice(-LAT_WIN).map(v => (typeof v === 'number' && Number.isFinite(v) && v >= 0 ? v : null))
        : [];
      next.links[key] = {
        key,
        state: safeText(raw.state, 32, 'unavailable').toLowerCase(),
        currentMs: safeNum(raw.current_ms, null),
        lastOkMs: safeNum(raw.last_ok_ms, null),
        lastOkAt: safeNum(raw.last_ok_at, null),
        reason: safeText(raw.reason, 64, '').toLowerCase(),
        samples,
      };
    }
    return next;
  };

  const applyLatencyTick = (cur, doc) => {
    if (!doc || typeof doc !== 'object' || !doc.links || typeof doc.links !== 'object') return cur;
    const next = cur || createEmptyLatencyState();
    next.status = safeText(doc.status, 32, 'unavailable').toLowerCase();
    next.reason = safeText(doc.reason, 64, '').toLowerCase();
    next.ts = safeNum(doc.ts, null);
    for (const key of LINK_ORDER) {
      const delta = doc.links[key];
      const target = next.links[key];
      if (!delta || typeof delta !== 'object' || !target) continue;
      const st = safeText(delta.s, 32, 'unavailable').toLowerCase();
      const ms = safeNum(delta.m, null);
      target.state = st;
      target.currentMs = ms;
      const okMs = safeNum(delta.ok, null);
      if (okMs !== null) target.lastOkMs = okMs;
      const okAt = safeNum(delta.at, null);
      if (okAt !== null) target.lastOkAt = okAt;
      target.reason = safeText(delta.r, 64, '').toLowerCase();
      if (st !== 'unavailable') {
        target.samples.push(ms);
        if (target.samples.length > LAT_WIN) target.samples.splice(0, target.samples.length - LAT_WIN);
      }
    }
    return next;
  };

  const reducedMotion = () =>
    typeof window.matchMedia === 'function' && window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  const patchLatencyElement = (elNode, latency, { animate = false } = {}) => {
    if (!elNode || !latency || !latency.links) return;
    const key = elNode.dataset.latLink;
    const meta = key && LINK_META[key];
    const link = key && latency.links[key];
    if (!meta || !link) return;
    const mini = elNode.hasAttribute('data-lat-mini');
    const now = describeLinkNow(link, latency.status, latency.reason);
    const maxVal = linkScaleMax(link.samples, mini);

    elNode.dataset.state = now.state;
    const line = elNode.querySelector('[data-lat-line]');
    const lost = elNode.querySelector('[data-lat-lost]');
    if (line) line.setAttribute('d', linkGraphPath(link.samples, maxVal, LAT_WIN));
    if (lost) lost.setAttribute('d', linkLostPath(link.samples, LAT_WIN));

    const nowEl = elNode.querySelector('[data-lat-now]');
    if (nowEl) {
      const nextCls = `lat-now t-${now.tone}`;
      if (nowEl.className !== nextCls) nowEl.className = nextCls;
      const sgEl = nowEl.querySelector('.sg');
      if (sgEl) sgEl.className = `sg g-${now.g}`;
      const bEl = nowEl.querySelector('b');
      if (bEl && bEl.textContent !== String(now.big)) bEl.textContent = String(now.big);
      let smEl = nowEl.querySelector('small');
      if (now.unit) {
        if (!smEl) {
          smEl = document.createElement('small');
          nowEl.appendChild(smEl);
        }
        if (smEl.textContent !== now.unit) smEl.textContent = now.unit;
      } else if (smEl) {
        smEl.remove();
      }
    }

    if (mini) {
      elNode.setAttribute('aria-label', `${meta.name} ${now.text}`);
    } else {
      const stats = computeLinkStats(link.samples);
      const setTxt = (k, t) => {
        const node = elNode.querySelector(`[data-lat-${k}]`);
        if (node && node.textContent !== t) node.textContent = t;
      };
      setTxt('median', stats.median === null ? 'none' : `${fmtLatencyMs(stats.median)} ms`);
      setTxt('p95', stats.p95 === null ? 'none' : `${fmtLatencyMs(stats.p95)} ms`);
      setTxt('worst', stats.worst === null ? 'none' : `${fmtLatencyMs(stats.worst)} ms`);
      setTxt('lostn', `${stats.lost} of ${stats.n}`);
      setTxt('note', now.state === 'stale' ? now.text : now.note);
      if (Number(elNode.dataset.max) !== maxVal) {
        elNode.dataset.max = String(maxVal);
        const wy = `${((LAT_WARN_MS / maxVal) * 100).toFixed(2)}%`;
        setTxt('ymax', String(maxVal));
        const yw = elNode.querySelector('[data-lat-ywarn]');
        const wl = elNode.querySelector('[data-lat-warn]');
        if (yw) yw.style.bottom = wy;
        if (wl) wl.style.bottom = wy;
      }
      const plot = elNode.querySelector('[data-lat-plot]');
      if (plot) plot.setAttribute('aria-label', linkPlotAriaLabel(meta.name, stats, now));
    }

    const svg = elNode.querySelector('[data-lat-svg]');
    if (animate && svg && typeof svg.animate === 'function' && !reducedMotion() && now.state !== 'unavailable') {
      if (elNode._latAnim) elNode._latAnim.cancel();
      elNode._latAnim = svg.animate(
        [{ transform: `translateX(${(100 / LAT_WIN).toFixed(4)}%)` }, { transform: 'translateX(0)' }],
        { duration: LAT_STEP_MS, easing: 'linear' },
      );
    }
  };

  // ---- Topology SVG (exact v3.2.4 geometry, D2 both release versions with no lag count) ----
  const topoSvgMarkup = (tw, m, selectedNode, drawerOpen, latency = null) => {
    const OK = '#82d9a0', BAD = '#f07178', WARN = '#e5c07b', INFO = '#82b4ff', NEU = '#d4868b';
    const col = info => (info.state === 'offline' ? BAD : info.state === 'unchecked' ? NEU : OK);
    const mark = info => (info.state === 'offline' ? '✕' : info.state === 'unchecked' ? '?' : '✓');
    const S = k => m.nodesInfo[k] || nodeStatusInfo(null, k);
    const deviceCount = devices.length === 1 ? 'one device' : `${devices.length} devices`;
    const viewerTitle = viewer ? 'https://' + viewer : 'Viewer disabled';

    const edgeMonFail = m.mon.complete && m.mon.items.some(it => it.key.startsWith('edge/') && it.level === 'FAIL');
    const eCol = S('edge').state === 'offline' || edgeMonFail ? BAD : col(S('edge'));

    const T0 = (x, y, s, cls, fill, anchor) =>
      `<text x="${x}" y="${y}" class="${cls}"${fill ? ` fill="${fill}"` : ''}${anchor ? ` text-anchor="${anchor}"` : ''}>${C.esc(s)}</text>`;
    const TSG = { '✓': 'ok', '✕': 'danger', '!': 'warn', '?': 'unknown' };
    const TFS = { nt: 12, ns: 11, nm: 11 };
    const T = (x, y, s, cls, fill, anchor) => {
      const str = String(s);
      const g = !anchor && str[1] === ' ' && TSG[str[0]];
      if (!g) return T0(x, y, str, cls, fill, anchor);
      const fs = TFS[cls] || 11, cap = fs * 0.66, ch = fs * 0.6;
      return `<use href="#sg-${g}" class="tsg" data-sg="${g}" aria-hidden="true" x="${(x + (ch - cap) / 2).toFixed(2)}" y="${(y - cap).toFixed(2)}" width="${cap.toFixed(2)}" height="${cap.toFixed(2)}" fill="${fill || NEU}"/>${T0(x + 2 * ch, y, str.slice(2), cls, fill, anchor)}`;
    };
    const node = (x, y, w, h, title, lines, o = {}) => {
      const pickAttr = o.pick
        ? ` role="button" tabindex="0" data-node-pick="${C.esc(o.pick)}" aria-label="${C.esc(o.label || `${NODE_LABELS[o.pick] || title}: open detail`)}" aria-pressed="${drawerOpen && selectedNode === o.pick ? 'true' : 'false'}"`
        : '';
      const topoAttr = o.topoNode ? ` data-topo-node="${C.esc(o.topoNode)}"` : '';
      const g = `<g transform="translate(${x},${y})"${pickAttr}${topoAttr}><rect class="n${o.hub ? ' hub' : ''}" width="${w}" height="${h}"${o.dash ? ' stroke-dasharray="3 3"' : ''}/><rect width="3" height="${h}" fill="${o.col || '#986f72'}"/>${T(14, 21, title, 'nt')}${lines.map(([s, f], i) => T(14, 39 + i * 16, s, f ? 'ns' : 'nm', f, null)).join('')}</g>`;
      return o.href ? `<a href="${C.url(o.href)}" aria-label="${C.esc(o.label || title)}">${g}</a>` : g;
    };
    const link = (d, c, o = {}) =>
      `<path class="lk" aria-hidden="true" d="${d}" stroke="${c}"${o.dash ? ' stroke-dasharray="4 4"' : ''}${o.w ? ` stroke-width="${o.w}"` : ''}${o.topoLink ? ` data-topo-link="${C.esc(o.topoLink)}"` : ''}/>`;
    const devPick = k => ({
      pick: k,
      label: `${NODE_LABELS[k]}: ${S(k).word}. Open its detail`,
    });

    const certLine = !m.certItem
      ? ['? certificate not collected', NEU]
      : m.certItem.level === 'PASS'
        ? ['✓ wildcard certificate', OK]
        : m.certItem.level === 'UNKNOWN'
          ? ['? wildcard certificate', NEU]
          : ['! wildcard certificate', m.certItem.level === 'FAIL' ? BAD : WARN];
    const certCol = !m.certItem || m.certItem.level === 'UNKNOWN' ? NEU
      : m.certItem.level === 'PASS' ? OK
        : m.certItem.level === 'FAIL' ? BAD : WARN;

    const prevTitle = !m.prev.available || m.prev.running === null
      ? 'Previews · not collected'
      : m.prev.partial ? `Previews · ${m.prev.running}+ partial` : `Previews · ${m.prev.running}`;
    const prevAria = !m.prev.available || m.prev.running === null
      ? 'Previews: not collected. Open the Previews page'
      : `Previews: ${m.prev.running}. Open the Previews page`;

    const devVersions = m.devRelease || m.orcaVersion
      ? `${m.devRelease || 'not collected'} · Orca ${m.orcaVersion || 'not collected'}`
      : 'versions not collected';
    const devLine1 = `${mark(S('dev'))} ${S('dev').word} · ${devVersions}`;
    const ramBrief = m.mem.checked ? `RAM ${m.mem.ramApps} / ${m.mem.ramTotal} GiB` : 'RAM not checked';
    const edgeVersionText = m.edgeRelease
      ? (m.edgeAgeText ? `${m.edgeRelease} · ${m.edgeAgeText}` : m.edgeRelease)
      : '';
    const edgeRelWide = edgeVersionText ? `✓ ${edgeVersionText}` : '? not collected';
    const edgeOffline = S('edge').state === 'offline';
    const edgeRelNarrow = edgeVersionText
      ? `${mark(S('edge'))} ${S('edge').word} · ${edgeVersionText}`
      : `${mark(S('edge'))} ${S('edge').word} · not collected`;
    const lineWidth = (value, fs = TFS.ns) => 28 + Math.ceil(String(value).length * fs * 0.6);

    // Below 936 px the columns would touch: the map stands upright instead.
    if (tw < 936) {
      const W = Math.max(330, Math.round(tw)), cx = W / 2;
      const columns = Math.min(3, devices.length), nw = Math.floor((W - 8) / columns) - 8;
      const extra = (Math.ceil(devices.length / columns) - 1) * 116;
      const slots = devices.map((key, i) => ({
        key, x: 8 + (i % columns) * (nw + 8), y: 28 + Math.floor(i / columns) * 116,
      }));
      const devLines = k => {
        const info = S(k);
        if (info.state === 'offline') {
          return [['✕ offline', BAD], [info.seenHM ? `seen ${info.seenHM}` : 'seen —', null]];
        }
        return [[`${mark(info)} ${info.word}`, col(info)]];
      };
      const devLine2 = m.working === null
        ? `${ramBrief} · agents not read`
        : `${ramBrief} · ${m.working} working`;
      const viewerX = edge ? 24 : 8;
      const viewerW = edge ? W - 48 : W - 16;
      const viewerY = 236, viewerH = 52;
      let edgeW = Math.min(W - 16, Math.max(220, lineWidth(edgeRelNarrow)));
      const edgeY = 340;
      const edgeH = edgeOffline ? 72 : 52;
      const edgeBottom = edgeY + edgeH;
      let edgeLines = [[edgeRelNarrow, col(S('edge'))]];
      if (edgeOffline) {
        const edgeVersionLine = edgeVersionText || 'not collected';
        edgeW = Math.min(W - 16, Math.max(220, lineWidth(`✕ ${S('edge').word}`), lineWidth(edgeVersionLine, TFS.nm)));
        edgeLines = [[`✕ ${S('edge').word}`, BAD], [edgeVersionLine, null]];
      }
      const privH = (edge ? edgeBottom + 6 : 298) + extra;
      const pubY = edgeBottom + 14;
      const pubH = 96;
      const H = edge ? pubY + pubH + extra : privH;
      const at = (x, y) => `left:${((x / W) * 100).toFixed(2)}%;top:${((y / H) * 100).toFixed(2)}%`;
      const narrowChips = latency
        ? [
          ...slots.map(({ key, x, y }) => linkChipMarkup(key, latency, {
            num: W < 520, cls: W < 520 ? 'on-link' : 'on-link mid', style: at(x + nw / 2, y + 90),
          })),
          edge && linkChipMarkup('edge', latency, { num: W < 520, cls: W < 520 ? 'on-link' : 'on-link mid', style: at(cx, 321 + extra) }),
        ].join('')
        : '';
      const narrowAria = edge
        ? `Network topology, top to bottom. Private tailnet: ${deviceCount}, the dev hub with the private viewer, and the gateway. Public internet: previews through the gateway.`
        : `Network topology, top to bottom. Private tailnet: ${deviceCount} and the dev hub with the private viewer.`;
      return `<svg class="topo-svg" viewBox="0 0 ${W} ${H}" role="group" aria-label="${C.esc(narrowAria)}">
        <rect class="z" data-topo-zone="private" aria-hidden="true" x="0" y="0" width="${W}" height="${privH}"/>${T(10, 18, 'TAILNET · PRIVATE', 'zl')}
        ${slots.map(({ key, x, y }) => {
          const mid = x + nw / 2, bottom = y + 62;
          const path = y === 28 + extra
            ? `M${mid} ${bottom} v28 H${cx} V${150 + extra}`
            : `M${mid} ${bottom} v28 H4 V${118 + extra} H${cx} V${150 + extra}`;
          return link(path, col(S(key)), { dash: S(key).state !== 'online' });
        }).join('')}
        ${slots.map(({ key, x, y }) => node(x, y, nw, 62, NODE_LABELS[key], devLines(key),
          { col: col(S(key)), dash: S(key).state !== 'online', ...devPick(key) })).join('')}
        <g transform="translate(0,${extra})">
        ${edge ? `<rect class="z" data-topo-zone="public" aria-hidden="true" x="0" y="${pubY}" width="${W}" height="${pubH}"/>${T(10, pubY + 18, 'PUBLIC INTERNET', 'zl')}` : ''}
        ${link(`M${cx} 222 V${viewerY}`, certCol, { topoLink: 'dev-viewer' })}
        ${edge ? link(`M${cx - 130} 186 H10 V302 H${cx} V${edgeY}`, eCol, { w: 2, topoLink: 'dev-edge' }) + link(`M${cx} ${edgeBottom} V${pubY + 30}`, OK, { topoLink: 'edge-previews' }) : ''}
        ${node(cx - 130, 150, 260, 72, dev + ' · hub', [[devLine1, col(S('dev'))], [devLine2, null]], { hub: true, col: col(S('dev')), ...devPick('dev') })}
        ${node(viewerX, viewerY, viewerW, viewerH, viewerTitle, [certLine], { col: certCol, topoNode: 'viewer' })}
        ${edge ? node(cx - edgeW / 2, edgeY, edgeW, edgeH, edge, edgeLines, { col: eCol, ...devPick('edge') }) : ''}
        ${edge ? node(8, pubY + 30, W - 16, 52, prevTitle, [['public addresses under *.' + preview, null]], { col: INFO, href: '/previews', label: prevAria, topoNode: 'previews' }) : ''}
        </g>
      </svg>${narrowChips}`;
    }

    const W = Math.round(tw), H = Math.max(300, devices.length * 84 + 48), pad = 14;
    const deviceY = i => 66 + i * 84;
    const hy = 56, hh = 92;
    const vy = 180, vh = 60;
    let dw, hw, ew = 0, pw = 0, gap, xd, xh, xe = 0, xp = 0, zx = W;
    if (edge) {
      dw = Math.min(190, Math.max(138, W * 0.17));
      hw = Math.min(280, Math.max(214, W * 0.26));
      ew = Math.min(200, Math.max(150, W * 0.16));
      pw = Math.min(300, Math.max(196, W * 0.24));
      if (latency) {
        // C18 pinned-style geometry: give link labels room between nodes before shrinking below minimums.
        const spare = [dw - 138, hw - 214, ew - 150, pw - 196];
        const sum = spare[0] + spare[1] + spare[2] + spare[3];
        const shortage = 84 * 3 - (W - 2 * pad - dw - hw - ew - pw);
        const k = sum > 0 ? Math.min(1, Math.max(0, shortage) / sum) : 0;
        dw -= spare[0] * k;
        hw -= spare[1] * k;
        ew -= spare[2] * k;
        pw -= spare[3] * k;
      }
      const g = (W - 2 * pad - dw - hw - ew - pw) / 3.6;
      gap = g * 1.2;
      xd = pad;
      xh = xd + dw + gap;
      xe = xh + hw + gap;
      xp = W - pad - pw;
      zx = xe + ew + (xp - xe - ew) / 2;
    } else {
      dw = Math.min(220, Math.max(138, W * 0.24));
      hw = Math.min(340, Math.max(240, W * 0.36));
      gap = Math.min(180, Math.max(84, (W - 2 * pad - dw - hw) / 2));
      xd = pad;
      xh = xd + dw + gap;
    }
    const showChips = Boolean(latency) && gap >= 70;
    const stackChips = gap < 128;
    const devLine = k => [`${mark(S(k))} ${S(k).word}`, col(S(k))];
    const ramLine = m.mem.checked ? `${ramBrief} · ${m.mem.ramPct}%` : ramBrief;
    const agentsLine = m.working === null ? 'agents not read' : `${m.working} ${m.working === 1 ? 'agent' : 'agents'} working`;
    const at = (x, y) => `left:${((x / W) * 100).toFixed(2)}%;top:${((y / H) * 100).toFixed(2)}%`;
    const wideChips = showChips
      ? [
        ...devices.map((key, i) => linkChipMarkup(key, latency, {
          cls: `on-link${stackChips ? ' stack' : ''}`, style: at(xd + dw + (gap - 10) / 2, deviceY(i) - 4),
        })),
        edge && linkChipMarkup('edge', latency, { cls: `on-link${stackChips ? ' stack' : ''}`, style: at(xh + hw + gap / 2, 97) }),
      ].join('')
      : '';
    const turnX = showChips ? xh - 10 : xh - gap * 0.42;
    const wideAria = edge
      ? `Network topology, left to right. Private tailnet: ${deviceCount}, the dev hub with the private viewer, and the gateway. Public internet: previews through the gateway.`
      : `Network topology, left to right. Private tailnet: ${deviceCount} and the dev hub with the private viewer.`;

    return `<svg class="topo-svg" viewBox="0 0 ${W} ${H}" role="group" aria-label="${C.esc(wideAria)}">
      <rect class="z" data-topo-zone="private" aria-hidden="true" x="0" y="0" width="${edge ? zx - 6 : W}" height="${H}"/>${T(pad, 20, 'TAILNET · PRIVATE', 'zl')}${edge ? `<rect class="z" data-topo-zone="public" aria-hidden="true" x="${zx + 6}" y="0" width="${W - zx - 6}" height="${H}"/>${T(zx + 6 + pad, 20, 'PUBLIC INTERNET', 'zl')}` : ''}
      ${devices.map((key, i) => {
        const y = deviceY(i), target = Math.max(hy + 20, Math.min(y, hy + hh - 20));
        return link(`M${xd + dw} ${y} H${turnX} V${target} H${xh}`, col(S(key)), { dash: S(key).state !== 'online' });
      }).join('')}
      ${link(`M${xh + hw / 2} ${hy + hh} V${vy}`, certCol, { topoLink: 'dev-viewer' })}
      ${edge ? link(`M${xh + hw} 102 H${xe}`, eCol, { w: 2, topoLink: 'dev-edge' }) + link(`M${xe + ew} 102 H${xp}`, OK, { topoLink: 'edge-previews' }) : ''}
      ${devices.map((key, i) => node(xd, deviceY(i) - 28, dw, 56, NODE_LABELS[key], [devLine(key)],
        { col: col(S(key)), dash: S(key).state !== 'online', ...devPick(key) })).join('')}
      ${node(xh, hy, hw, hh, dev + ' · hub', [[devLine1, col(S('dev'))], [ramLine, null], [agentsLine, null]], { hub: true, col: col(S('dev')), ...devPick('dev') })}
      ${node(xh, vy, hw, vh, viewerTitle, [certLine], { col: certCol, topoNode: 'viewer' })}
      ${edge ? node(xe, 64, ew, 76, edge, [[edgeRelWide, eCol], devLine('edge')], { col: eCol, ...devPick('edge') }) : ''}
      ${edge ? node(xp, 72, pw, 60, prevTitle, [['under *.' + preview, null]], { col: INFO, href: '/previews', label: prevAria, topoNode: 'previews' }) : ''}
    </svg>${wideChips}`;
  };

  const closeBtnMarkup = (label = 'Close node detail') =>
    `<button type="button" class="btn ghost ibtn sm" data-sys-close aria-label="${C.esc(label)}">${C.ic('close', 'ic-xs')}</button>`;

  const nodeDrawerMarkup = (m, nodeKey, side, sheet, latency = null) => {
    const cls = `drw${side ? '' : ' flat'}${sheet && nodeKey !== 'dev' ? ' sheet' : ''}`;
    if (nodeKey === 'dev' || !Object.hasOwn(NODE_LABELS, nodeKey)) {
      const info = m.nodesInfo.dev;
      const prevTxt = !m.prev.available || m.prev.running === null
        ? 'not collected'
        : m.prev.partial
          ? `${m.prev.running}+ running (partial)`
          : (m.prev.running ? `${m.prev.running} running` : 'None running');
      const prevBtnTxt = m.prev.available && m.prev.running !== null
        ? (m.prev.partial ? `Previews (${m.prev.running}+)` : `Previews (${m.prev.running})`)
        : 'Previews';
      return `<aside class="drw${side ? '' : ' flat'}" aria-label="Node detail" data-node="dev"><div class="drw-hd"><div><h3>${C.esc(dev)}</h3><div class="sub">${C.st(info.tone, info.word)}<span>${C.esc(`read ${m.snapshotHM}`)}</span></div></div>${closeBtnMarkup()}</div>
        <div class="drw-body">
          <div class="drw-sec"><span class="eyebrow">Release</span><div class="pipe-row"><span class="pipe-step on">${C.sg(m.devRelease ? 'ok' : 'unknown')}${C.esc(`installed ${m.devRelease || 'not collected'}`)}</span><span>→</span><span class="pipe-step">${C.esc(`reboot ${m.devReboot}`)}</span></div></div>
          <div class="drw-sec"><span class="eyebrow">Orca and memory</span><dl class="kv-grid"><dt>Orca</dt><dd>${C.esc(m.orcaVersion || 'not collected')}</dd><dt>Agents</dt><dd>${C.esc(m.working === null ? 'not read' : `${m.working} working`)}</dd><dt>RAM, apps</dt><dd data-sys-ram-text>${C.esc(m.mem.checked ? `${m.mem.ramApps} / ${m.mem.ramTotal} GiB · ${m.mem.ramPct}%` : 'not checked')}</dd></dl>${m.mem.checked ? `<div class="gauge-bar" role="img" aria-label="${C.esc(m.mem.chartAriaLabel)}"><div class="gauge-fill" style="width:${m.mem.appsWidthPct}%"></div><div class="gauge-fill cache" style="width:${m.mem.cacheWidthPct}%"></div></div>` : ''}</div>
          <div class="drw-sec"><span class="eyebrow">Previews</span><div class="ph-ctl-row"><span data-sys-previews-text>${C.esc(prevTxt)}</span><a href="/previews" class="btn sm">${C.esc(prevBtnTxt)}</a></div></div>
          <div class="drw-sec"><span class="eyebrow">Machine</span><a href="/system/machine" class="btn sm" style="align-self:flex-start">Open machine care</a></div>
        </div></aside>`;
    }

    if (nodeKey === 'edge') {
      const info = m.nodesInfo.edge;
      const installedTxt = m.edgeRelease
        ? (m.edgeAgeText ? `${edge} ${m.edgeRelease} · ${m.edgeAgeText}` : `${edge} ${m.edgeRelease}`)
        : 'not collected';
      const judged = (key, wordsFn) => {
        if (!m.mon.complete) return C.st('unknown', m.mon.incomplete || m.mon.status === 'oversized' ? 'partial' : 'not collected');
        const f = m.mon.byKey[key] || null;
        if (!f) return C.st('unknown', 'not collected');
        const when = f.judgedHM ? `<span class="t-m">${C.esc(`judged ${f.judgedHM}`)}</span>` : '';
        return `${C.st(monTone(f.level), wordsFn(f))}${when}`;
      };
      const edgeMeter = latency
        ? `<div class="drw-sec" data-sys-latency-sec><span class="eyebrow">Link to ${C.esc(edge)}</span>${linkMeterMarkup('edge', latency)}</div>`
        : '';
      return `<aside class="${cls}" aria-label="Node detail" data-node="edge"><div class="drw-hd"><div><h3>${C.esc(edge)}</h3><div class="sub">${C.st(info.tone, info.word)}<span>${C.esc(`read ${m.snapshotHM}`)}</span></div></div>${closeBtnMarkup()}</div>
        <div class="drw-body">
          ${edgeMeter}
          <div class="drw-sec"><span class="eyebrow">Release</span><dl class="kv-grid"><dt>Installed</dt><dd>${C.esc(installedTxt)}</dd></dl></div>
          <div class="drw-sec"><span class="eyebrow">om-monitor</span><dl class="kv-grid"><dt>Certificate</dt><dd class="hb-dd">${judged('edge/certificate', certDrawerWords)}</dd><dt>Renewal timer</dt><dd class="hb-dd">${judged('edge/tls-renewal', f => f.detail || f.level.toLowerCase())}</dd><dt>nginx</dt><dd class="hb-dd">${judged('edge/nginx', f => f.detail || f.level.toLowerCase())}</dd></dl></div>
        </div></aside>`;
    }

    const info = m.nodesInfo[nodeKey];
    const stateTxt = info.state === 'unchecked' ? 'not checked' : info.state;
    const seenTxt = info.state === 'offline' ? (info.seenHM || '—') : info.state === 'unchecked' ? 'not checked' : m.snapshotHM;
    const linkMeter = latency && Object.hasOwn(LINK_META, nodeKey)
      ? `<div class="drw-sec" data-sys-latency-sec><span class="eyebrow">Link to dev</span>${linkMeterMarkup(nodeKey, latency)}</div>`
      : '';
    return `<aside class="${cls}" aria-label="Node detail" data-node="${C.esc(nodeKey)}"><div class="drw-hd"><div><h3>${C.esc(NODE_LABELS[nodeKey])}</h3><div class="sub">${C.st(info.tone, info.word)}<span>${C.esc(`read ${m.snapshotHM}`)}</span></div></div>${closeBtnMarkup()}</div>
      <div class="drw-body">${linkMeter}<div class="drw-sec"><dl class="kv-grid"><dt>State</dt><dd>${C.esc(stateTxt)}</dd><dt>Seen</dt><dd>${C.esc(seenTxt)}</dd><dt>Read</dt><dd>${C.esc(m.snapshotHM)}</dd></dl></div></div></aside>`;
  };

  // ---- System page rendering (`system-network`) ----
  const nodeFromPath = () => {
    const parts = location.pathname.replace(/\/+$/, '').split('/').filter(Boolean);
    if (parts[0] !== 'system' || parts.length < 2) return null;
    return Object.hasOwn(NODE_SLUGS, parts[1]) ? NODE_SLUGS[parts[1]] : null;
  };

  const renderSystem = async el => {
    const root = el.closest('[data-page-root]');
    const page = el.closest('.page');
    if (!root || !page) return;

    const initialNode = nodeFromPath();
    const state = {
      data: null,
      latency: null,
      latencyDirty: false,
      selectedNode: initialNode,
      drawerOpen: initialNode !== null,
      loading: true,
      refreshing: false,
      requestError: false,
      errorDetail: '',
    };

    const visibleLatNodes = new WeakMap();
    const latIO = typeof IntersectionObserver === 'function'
      ? new IntersectionObserver(entries => {
        for (const entry of entries) {
          visibleLatNodes.set(entry.target, entry.isIntersecting);
          if (!entry.isIntersecting) {
            if (entry.target._latAnim) {
              entry.target._latAnim.cancel();
              entry.target._latAnim = null;
            }
          } else if (state.latency && !document.hidden) {
            patchLatencyElement(entry.target, state.latency, { animate: false });
          }
        }
      })
      : null;

    const observeLatencyNodes = () => {
      if (!latIO) return;
      latIO.disconnect();
      for (const node of el.querySelectorAll('[data-lat-link]')) {
        visibleLatNodes.set(node, true);
        latIO.observe(node);
      }
    };

    const patchVisibleLatency = ({ animate = false } = {}) => {
      if (!state.latency || !el.isConnected) return;
      if (document.hidden) {
        state.latencyDirty = true;
        return;
      }
      state.latencyDirty = false;
      for (const node of el.querySelectorAll('[data-lat-link]')) {
        if (latIO && visibleLatNodes.get(node) === false) continue;
        patchLatencyElement(node, state.latency, { animate });
      }
    };

    const getBarOpts = m => {
      if (state.loading) return { status: 'System · loading…', tone: 'warn' };
      if (state.requestError && !state.data) return { status: 'System · request failed', tone: 'danger' };
      if (state.requestError) return { status: `Refresh failed · read ${m.snapshotHM}`, tone: 'warn' };
      if (m.mon.status === 'oversized' || m.mon.incomplete) {
        return { status: `System · read ${m.snapshotHM} · findings partial`, tone: 'warn' };
      }
      if (!m.mon.available || m.mon.items.length === 0) {
        return { status: `System · read ${m.snapshotHM} · findings not collected`, tone: 'warn' };
      }
      if (m.mon.lookItems.length > 0) {
        return { status: `System · read ${m.snapshotHM} · ${m.mon.lookItems.length} need a look`, tone: 'warn' };
      }
      return { status: `System · read ${m.snapshotHM} · nothing needs a look`, tone: 'ok' };
    };

    const draw = ({ restoreFocusSel = null } = {}) => {
      const suppressWorking = Boolean(state.requestError);
      const m = extractSystemModel(state.data, { suppressWorking });
      const W = root.clientWidth || window.innerWidth || 1440;
      const side = W >= 1280;
      const sheet = W < 600;
      const showDrawer = state.drawerOpen && state.selectedNode !== null && !state.loading && !(state.requestError && !state.data);
      const tw = side && showDrawer
        ? W - 40 - 380 - 16 - 26
        : W - (W < 600 ? 16 : W < 900 ? 24 : 40) - 26;

      if (W >= 900 && !root.style.minHeight) root.style.minHeight = '100vh';

      syncTopBar(page, el, getBarOpts(m));

      const initialError = Boolean(state.requestError && !state.data);
      const hdSummary = state.loading ? 'loading' : initialError ? 'request failed' : m.nodesN;
      const busy = state.loading || state.refreshing;
      const refreshLabel = state.loading ? 'Loading…' : state.refreshing ? 'Refreshing…' : 'Refresh';
      const readText = state.loading ? 'reading…' : initialError ? 'read failed' : `read ${m.snapshotHM}`;
      const errorTag = !initialError && state.requestError ? 'refresh failed' : '';

      const bodyMarkup = state.loading
        ? '<div class="empty inline" data-sys-loading><b>Loading system snapshot</b><span>Reading local machine, tailnet and monitor state on request.</span></div>'
        : initialError
          ? `<div class="empty inline" data-sys-error><span class="eg t-danger">${C.sg('danger')}</span><b>Could not load system snapshot</b><span>${C.esc(state.errorDetail || 'Request failed. Press Refresh to try again.')}</span></div>`
          : `<div class="panel-body"><div class="topo-wrap">${topoSvgMarkup(tw, m, state.selectedNode, state.drawerOpen, state.latency)}</div></div>`;

      const mainCol = `<div class="col"><section class="panel"><div class="panel-hd"><span class="hd-l">Network <span class="hd-n">${C.esc(hdSummary)}</span></span><span class="hd-r">${refreshControlMarkup(readText, { busy, label: refreshLabel, errorTag })}</span></div>${bodyMarkup}</section>${monPanelMarkup(m.mon, { loading: state.loading, initialError, errorDetail: state.errorDetail, group: 'sysneeds' })}</div>`;
      const html = showDrawer
        ? `<div class="sys-split" data-check-pair="sysmain">${mainCol}${nodeDrawerMarkup(m, state.selectedNode, side, sheet, state.latency)}</div>`
        : mainCol;
      el.replaceChildren(nodes(html));
      observeLatencyNodes();

      if (restoreFocusSel) {
        const target = page.querySelector(restoreFocusSel);
        if (target && !target.disabled && typeof target.focus === 'function') target.focus({ preventScroll: true });
      }
    };

    const loadSnapshot = async ({ fromRefresh = false } = {}) => {
      if (state.refreshing) return;
      if (fromRefresh) {
        state.refreshing = true;
        const btn = el.querySelector('[data-sys-refresh]');
        if (btn) {
          btn.disabled = true;
          const lbl = btn.querySelector('span');
          if (lbl) lbl.textContent = 'Refreshing…';
        }
      }
      try {
        const snap = await apiGet('/api/system');
        if (!snap || typeof snap !== 'object') throw new Error('Invalid snapshot');
        state.data = snap;
        state.requestError = false;
        state.errorDetail = '';
      } catch (err) {
        state.requestError = true;
        const msg = safeText(err && err.message ? String(err.message) : '', 80, 'Request failed');
        state.errorDetail = `${msg}. Press Refresh to try again.`;
      } finally {
        state.loading = false;
        state.refreshing = false;
        el.removeAttribute('aria-busy');
      }
    };

    const selectNode = (key, { restoreFocus = false } = {}) => {
      if (!Object.hasOwn(NODE_LABELS, key)) return;
      state.selectedNode = key;
      state.drawerOpen = true;
      const nextPath = '/system/' + (SLUG_FOR_NODE[key] || dev);
      if (location.pathname !== nextPath) history.pushState(null, '', nextPath + location.search);
      draw({ restoreFocusSel: restoreFocus ? `[data-node-pick="${key}"]` : null });
    };

    const closeDrawer = () => {
      const prev = state.selectedNode;
      state.drawerOpen = false;
      state.selectedNode = null;
      if (location.pathname !== '/system') history.pushState(null, '', '/system' + location.search);
      draw({ restoreFocusSel: prev ? `[data-node-pick="${prev}"]` : null });
    };

    window.addEventListener('popstate', () => {
      if (!el.isConnected) return;
      const next = nodeFromPath();
      state.selectedNode = next;
      state.drawerOpen = next !== null;
      draw();
    });

    page.addEventListener('click', e => {
      const refreshBtn = e.target.closest && e.target.closest('[data-sys-refresh]');
      if (refreshBtn) {
        loadSnapshot({ fromRefresh: true }).then(() => draw({ restoreFocusSel: '[data-sys-refresh]' }));
        return;
      }
      const copyBtn = e.target.closest && e.target.closest('[data-copy-cmd]');
      if (copyBtn) {
        const cmd = copyBtn.dataset.copyCmd || '';
        if (cmd && navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
          navigator.clipboard.writeText(cmd).catch(() => {});
        }
        return;
      }
      const nodePick = e.target.closest && e.target.closest('[data-node-pick]');
      if (nodePick) {
        selectNode(nodePick.dataset.nodePick);
        return;
      }
      if (e.target.closest && e.target.closest('[data-sys-close]')) {
        closeDrawer();
      }
    });
    page.addEventListener('keydown', e => {
      if (e.key !== 'Enter' && e.key !== ' ') return;
      const nodePick = e.target.closest && e.target.closest('[data-node-pick]');
      if (!nodePick) return;
      e.preventDefault();
      selectNode(nodePick.dataset.nodePick, { restoreFocus: true });
    });

    if (typeof ResizeObserver === 'function') {
      let lastW = root.clientWidth;
      const ro = new ResizeObserver(() => {
        const w = root.clientWidth;
        if (Math.abs(w - lastW) >= 2) {
          lastW = w;
          draw();
        }
      });
      ro.observe(root);
    }

    // Draw usable loading shell immediately before awaiting /api/system or fonts.
    draw();
    await loadSnapshot();
    draw();

    // Live link latency stream (#856 D63): one SSE connection while System is open; never polls.
    let linkEs = null;
    const closeLinkStream = () => {
      if (linkEs) {
        try { linkEs.close(); } catch (_) {}
        linkEs = null;
      }
      if (latIO) latIO.disconnect();
    };
    const onLatencyEvent = (ev, isSnapshot) => {
      if (!el.isConnected) {
        closeLinkStream();
        return;
      }
      let doc;
      try {
        doc = JSON.parse(ev.data);
      } catch (_) {
        return;
      }
      const hadLatency = state.latency !== null;
      state.latency = isSnapshot ? applyLatencySnapshot(state.latency, doc) : applyLatencyTick(state.latency, doc);
      if (!state.latency) return;
      if (!hadLatency) {
        if (!document.hidden) draw();
        else state.latencyDirty = true;
      } else {
        patchVisibleLatency({ animate: !isSnapshot });
      }
    };
    if (typeof EventSource === 'function') {
      linkEs = new EventSource('/api/om/comms/stream?scope=links');
      linkEs.addEventListener('latency_snapshot', ev => onLatencyEvent(ev, true));
      linkEs.addEventListener('latency', ev => onLatencyEvent(ev, false));
      document.addEventListener('visibilitychange', () => {
        if (!el.isConnected) {
          closeLinkStream();
          return;
        }
        if (!document.hidden && state.latency && state.latencyDirty) {
          if (!el.querySelector('[data-lat-link]')) draw();
          else patchVisibleLatency({ animate: false });
        }
      });
      window.addEventListener('pagehide', closeLinkStream);
      window.addEventListener('beforeunload', closeLinkStream);
    }
  };

  // ---- Machine page rendering (`system-machine`) ----
  const renderMachine = async el => {
    const root = el.closest('[data-page-root]');
    const page = el.closest('.page');
    if (!root || !page) return;

    const state = {
      data: null,
      loading: true,
      refreshing: false,
      requestError: false,
      errorDetail: '',
      showAllFiles: false,
      spaceMount: null,
      spaceDrill: null,
      memTab: 'services',
      memShowAll: false,
    };

    const computeMachineModel = () => {
      const suppressWorking = Boolean(state.requestError);
      const d = state.data && typeof state.data === 'object' ? state.data : {};
      const snapshotHM = chinaHM(d.snapshot_at) || '—';
      const mem = computeMemory(d.memory);
      const mon = extractMonitor(d.monitor_findings);
      const storage = extractStorage(d.storage);
      const prev = extractPreviews(d.previews);
      const agents = d.agents && typeof d.agents === 'object' ? d.agents : {};
      const working = !suppressWorking && agents.available === true
        && Number.isSafeInteger(agents.working) && agents.working >= 0
        ? agents.working
        : null;

      const rawPsi = d.pressure && typeof d.pressure === 'object' ? d.pressure : {};
      const readPsi = key => {
        const p = rawPsi[key];
        if (!p || p.checked !== true) return { checked: false, some: null, full: null };
        const some = safeNum(p.some_avg60);
        const full = safeNum(p.full_avg60);
        return {
          checked: some !== null || full !== null,
          some: some !== null ? +some.toFixed(1) : null,
          full: full !== null ? +full.toFixed(1) : null,
        };
      };
      const psi = { cpu: readPsi('cpu'), memory: readPsi('memory'), io: readPsi('io') };

      const loadObj = d.load && typeof d.load === 'object' ? d.load : {};
      const loadVals = loadObj.checked === true && Array.isArray(loadObj.values)
        ? loadObj.values.slice(0, 3).map(v => safeNum(v)).filter(v => v !== null)
        : [];
      const loadChecked = loadVals.length === 3;
      const load1 = loadChecked ? loadVals[0].toFixed(1) : 'not checked';

      const disks = d.disks && typeof d.disks === 'object' ? d.disks : {};
      const homeDisk = disks['/home'];
      const homeOkPct = homeDisk && homeDisk.status === 'ok' ? Math.round(pctClamp(homeDisk.used_percent)) : null;
      const initialError = Boolean(state.requestError && !state.data);

      let barStatus;
      let barTone;
      if (state.loading) {
        barStatus = 'Machine · loading…';
        barTone = 'warn';
      } else if (initialError) {
        barStatus = 'Machine · request failed';
        barTone = 'danger';
      } else if (state.requestError) {
        barStatus = `Refresh failed · read ${snapshotHM}`;
        barTone = 'warn';
      } else if (mem.checked) {
        barStatus = `Machine · read ${snapshotHM} · RAM ${mem.ramPct}% of ${mem.ramTotal} GiB${homeOkPct !== null ? ` · /home ${homeOkPct}%` : ''}`;
        barTone = mon.complete && mon.machineLookItems.length === 0 ? 'ok' : 'warn';
      } else {
        barStatus = `Machine · read ${snapshotHM} · not checked`;
        barTone = 'warn';
      }

      return {
        snapshotHM, mem, mon, storage, prev, working, suppressWorking,
        psi, loadChecked, load1, disks, barStatus, barTone, initialError,
      };
    };

    const draw = ({ restoreFocusSel = null } = {}) => {
      const m = computeMachineModel();
      const W = root.clientWidth || window.innerWidth || 1440;
      if (W >= 900 && !root.style.minHeight) root.style.minHeight = '100vh';

      syncTopBar(page, el, { status: m.barStatus, tone: m.barTone });

      const busy = state.loading || state.refreshing;
      const refreshLabel = state.loading ? 'Loading…' : state.refreshing ? 'Refreshing…' : 'Refresh';
      const readText = state.loading ? 'reading…' : m.initialError ? 'read failed' : `read ${m.snapshotHM}`;
      const errorTag = !m.initialError && state.requestError ? 'refresh failed' : '';

      const findingsBlock = machineFindingsMarkup(m.mon, { loading: state.loading, initialError: m.initialError });

      const psiCard = (key, name, reading, rightHtml, { thresholdPct = 0, ruleHtml = '' } = {}) => {
        if (state.loading) {
          return `<section class="psi-card" data-psi="${C.esc(key)}"><div class="p-name"><span>${C.esc(name)}</span>${rightHtml}</div><div class="p-val"><span>loading…</span></div></section>`;
        }
        if (!reading.checked || reading.some === null) {
          return `<section class="psi-card" data-psi="${C.esc(key)}"><div class="p-name"><span>${C.esc(name)}</span>${rightHtml}</div><div class="p-val"><span>${C.st('unknown', 'not checked')}</span></div>${ruleHtml}</section>`;
        }
        const fillW = Math.min(100, +(reading.some * 1.6).toFixed(2));
        const thMark = thresholdPct > 0 ? `<span class="psi-th" style="left:${+(thresholdPct * 1.6).toFixed(2)}%"></span>` : '';
        return `<section class="psi-card" data-psi="${C.esc(key)}"><div class="p-name"><span>${C.esc(name)}</span>${rightHtml}</div>
          <div class="p-val"><span>${C.esc(fmtPct(reading.some))}%</span><small>some, 60 s</small></div>
          <div class="gauge-bar psi-bar"><div class="gauge-fill" style="width:${fillW}%"></div>${thMark}</div>${ruleHtml}</section>`;
      };

      const fullRight = (r, period = '') => (r.checked && r.full !== null ? `<span class="t-m">${C.esc(`full ${r.full.toFixed(1)}%${period}`)}</span>` : '');
      const cpuRight = state.loading
        ? '<span class="t-m">loading</span>'
        : `${m.loadChecked ? `<span class="t-m">${C.esc(`load ${m.load1}`)}</span>` : '<span class="t-m">load not checked</span>'}${fullRight(m.psi.cpu, ' · 60 s')}`;

      const memFinding = m.mon.memPressureItem;
      const memBlind = m.mon.memPressureBlind;
      const showMemRule = !state.loading && !m.initialError && Boolean(memFinding || memBlind);
      let memRight = fullRight(m.psi.memory);
      let memRuleHtml = '';
      if (showMemRule) {
        const fullTxt = m.psi.memory.checked && m.psi.memory.full !== null ? ` · full ${m.psi.memory.full.toFixed(1)}%` : '';
        if (memBlind && !(memFinding && memFinding.sustained === true)) {
          memRight = C.st('unknown', 'monitor blind');
          memRuleHtml = '<div class="p-rule"><span>om-monitor could not read /proc/pressure/memory</span></div>';
        } else if (memFinding && (memFinding.sustained === true || (memFinding.sustained === undefined && memFinding.level !== 'PASS'))) {
          let statusTxt;
          if (memFinding.sampleState === 'recovering') {
            const g = memFinding.goodSweeps || 0;
            const r = memFinding.recoverSweeps || 4;
            statusTxt = `recovering · ${g}/${r} good`;
          } else if (memFinding.sampleState === 'unobserved' || memBlind) {
            statusTxt = 'under pressure · current not observed';
          } else {
            statusTxt = memFinding.badSweeps && memFinding.badSweeps >= 2
              ? `under pressure · ${memFinding.badSweeps} sweeps`
              : 'under pressure · sustained';
          }
          memRight = `<span class="st"><i class="sg t-warn g-warn" aria-hidden="true"></i><span>${C.esc(statusTxt)}</span></span>`;
          memRuleHtml = `<div class="p-rule"><span>${C.esc(`notes at some ≥ 10% or full > 1% for 2 sweeps${fullTxt}`)}</span></div>`;
        } else if (memFinding && memFinding.phase === 'pending') {
          memRight = `<span class="t-m">1 sweep · needs 2</span>`;
          memRuleHtml = `<div class="p-rule"><span>${C.esc(`notes at some ≥ 10% or full > 1% for 2 sweeps${fullTxt}`)}</span></div>`;
        } else {
          memRight = C.st('ok', 'calm');
          memRuleHtml = `<div class="p-rule"><span>${C.esc(`notes at some ≥ 10% or full > 1% for 2 sweeps${fullTxt}`)}</span></div>`;
        }
      }

      const cacheLegend = m.mem.ramCache !== null ? `cache ${m.mem.ramCache} GiB` : 'cache not reported';
      const freeLegend = m.mem.ramFree !== null ? `free ${m.mem.ramFree} GiB` : 'free not reported';
      const ramPanel = state.loading
        ? '<section class="panel" data-ram-panel><div class="panel-hd"><span class="hd-l">RAM <span class="hd-n">loading</span></span></div><div class="empty inline" data-sys-loading><b>Loading machine readings</b><span>Reading /proc/meminfo on request.</span></div></section>'
        : m.initialError
          ? `<section class="panel" data-ram-panel><div class="panel-hd"><span class="hd-l">RAM <span class="hd-n">request failed</span></span></div><div class="empty inline" data-sys-error><span class="eg t-danger">${C.sg('danger')}</span><b>Could not load machine snapshot</b><span>${C.esc(state.errorDetail || 'Request failed. Press Refresh to try again.')}</span></div></section>`
          : m.mem.checked
            ? `<section class="panel" data-ram-panel><div class="panel-hd"><span class="hd-l">RAM <span class="hd-n">${C.esc(`${m.mem.ramApps} of ${m.mem.ramTotal} GiB in use · ${m.mem.ramPct}%`)}</span></span></div>
                <div class="panel-body"><div class="fchart-legend"><span class="fchart-leg-i"><i class="ch-sw s1"></i>${C.esc(`apps ${m.mem.ramApps} GiB`)}</span><span class="fchart-leg-i"><i class="ch-sw s2"></i>${C.esc(cacheLegend)}</span><span class="fchart-leg-i">${C.esc(freeLegend)}</span></div>
                  <div class="gauge-bar lg" role="img" aria-label="${C.esc(m.mem.chartAriaLabel)}"><div class="gauge-fill" style="width:${m.mem.appsWidthPct}%"></div><div class="gauge-fill cache" style="width:${m.mem.cacheWidthPct}%"></div></div></div></section>`
            : '<section class="panel" data-ram-panel><div class="panel-hd"><span class="hd-l">RAM <span class="hd-n">not checked</span></span></div><div class="empty inline"><b>RAM: not checked</b><span>/proc/meminfo could not be read.</span></div></section>';

      const diskRowsHtml = ['/', '/home', '/boot'].map(mount => {
        if (state.loading) {
          return `<div class="disk-row" data-disk-mount="${C.esc(mount)}"><div class="disk-top"><b>${C.esc(mount)}</b><span class="dv">loading…</span></div></div>`;
        }
        const d = m.disks[mount];
        if (d && d.status === 'ok') {
          const pct = mount === '/boot' ? pctClamp(d.used_percent) : Math.round(pctClamp(d.used_percent));
          const freeTxt = fmtSpace(d.free_bytes);
          const sizeTxt = fmtSpace(d.total_bytes);
          const lvl = String(d.level || '').toUpperCase();
          const cls = lvl === 'FAIL' ? ' t-danger' : lvl === 'WARN' ? ' t-warn' : '';
          const fc = formatDiskForecast(m.storage, mount);
          const fcHtml = fc
            ? `<span class="disk-fc${fc.warn ? ' t-warn' : ''}" data-disk-forecast="${C.esc(fc.state)}">${C.esc(fc.text)}</span>`
            : '';
          return `<div class="disk-row" data-disk-mount="${C.esc(mount)}"><div class="disk-top"><b>${C.esc(mount)}</b><span class="dv${cls}">${pct}% · ${C.esc(freeTxt)} free</span></div>
            <div class="gauge-bar lg"><div class="gauge-fill" style="width:${pct}%"></div><span class="gauge-mark80"></span><span class="gauge-mark95"></span></div>
            <div class="disk-top">${fcHtml}<span class="disk-fc">${C.esc(`${sizeTxt} · marks at 80% and 95%`)}</span></div></div>`;
        }
        if (d && d.status === 'part_of_root') {
          return `<div class="disk-row" data-disk-mount="${C.esc(mount)}" data-home="part"><div class="disk-top"><b>/home is part of /</b></div></div>`;
        }
        if (d && d.status === 'not_collected') {
          return `<div class="disk-row" data-disk-mount="${C.esc(mount)}" data-home="none"><div class="disk-top"><b>/home: not collected</b></div></div>`;
        }
        return `<div class="disk-row" data-disk-mount="${C.esc(mount)}"><div class="disk-top"><b>${C.esc(mount)}</b><span class="dv">not checked</span></div></div>`;
      }).join('');

      const diskHdRight = m.storage.present
        ? 'marks at 80% and 95% · 24 h forecast'
        : 'marks at om-monitor’s 80% and 95%';
      const spaceBlock = spaceScanMarkup(m.storage, {
        loading: state.loading, initialError: m.initialError, showAllFiles: state.showAllFiles,
        activeMount: state.spaceMount, drillKey: state.spaceDrill,
      });

      const memBreakdownHtml = memBreakdownMarkup(m.storage.memoryServices, m.storage.memoryTools, {
        loading: state.loading, initialError: m.initialError, tab: state.memTab, showAll: state.memShowAll,
      });
      const ramSection = memBreakdownHtml
        ? `<div class="pair-row" data-check-pair="machram">${ramPanel}${memBreakdownHtml}</div>`
        : ramPanel;

      const html = `<div class="panel-hd flush"><span class="hd-l"><nav class="crumbs" aria-label="Breadcrumb"><a href="/system/${C.esc(dev)}">System</a><span>/</span><b>Machine care · ${C.esc(dev)}</b></nav></span><span class="hd-r">${refreshControlMarkup(readText, { busy, label: refreshLabel, errorTag })}</span></div>
        ${findingsBlock}
        <div class="psi-strip">
          ${psiCard('cpu', 'CPU pressure', m.psi.cpu, cpuRight)}
          ${psiCard('mem', 'Memory pressure', m.psi.memory, memRight, { thresholdPct: showMemRule ? 10 : 0, ruleHtml: memRuleHtml })}
          ${psiCard('io', 'IO pressure', m.psi.io, fullRight(m.psi.io))}
        </div>
        ${ramSection}
        <section class="panel"><div class="panel-hd"><span class="hd-l">Disks</span><span class="hd-r">${C.esc(diskHdRight)}</span></div>
          <div class="disk-grid">${diskRowsHtml}</div></section>
        ${spaceBlock}`;

      el.replaceChildren(nodes(html));
      // Machine snapshots and tab changes replace the service label nodes.
      C.utbStatusTips(el);
      if (restoreFocusSel) {
        const target = el.querySelector(restoreFocusSel);
        if (target && !target.disabled && typeof target.focus === 'function') target.focus({ preventScroll: true });
      }
    };

    const loadSnapshot = async ({ fromRefresh = false } = {}) => {
      if (state.refreshing) return;
      if (fromRefresh) {
        state.refreshing = true;
        const btn = el.querySelector('[data-sys-refresh]');
        if (btn) {
          btn.disabled = true;
          const lbl = btn.querySelector('span');
          if (lbl) lbl.textContent = 'Refreshing…';
        }
      }
      try {
        const snap = await apiGet('/api/system?view=machine');
        if (!snap || typeof snap !== 'object') throw new Error('Invalid snapshot');
        state.data = snap;
        state.requestError = false;
        state.errorDetail = '';
      } catch (err) {
        state.requestError = true;
        const msg = safeText(err && err.message ? String(err.message) : '', 80, 'Request failed');
        state.errorDetail = `${msg}. Press Refresh to try again.`;
      } finally {
        state.loading = false;
        state.refreshing = false;
        el.removeAttribute('aria-busy');
      }
    };

    el.addEventListener('click', e => {
      if (e.target.closest && e.target.closest('[data-sys-refresh]')) {
        loadSnapshot({ fromRefresh: true }).then(() => draw({ restoreFocusSel: '[data-sys-refresh]' }));
        return;
      }
      const memTabBtn = e.target.closest && e.target.closest('[data-mem-tab-btn]');
      if (memTabBtn) {
        const nextTab = memTabBtn.dataset.memTabBtn === 'tools' ? 'tools' : 'services';
        if (nextTab !== state.memTab) {
          state.memTab = nextTab;
          state.memShowAll = false;
          draw({ restoreFocusSel: `[data-mem-tab-btn="${nextTab}"]` });
        }
        return;
      }
      if (e.target.closest && e.target.closest('[data-mem-more]')) {
        state.memShowAll = !state.memShowAll;
        draw({ restoreFocusSel: '[data-mem-more]' });
        return;
      }
      if (e.target.closest && e.target.closest('[data-space-files-toggle]')) {
        state.showAllFiles = !state.showAllFiles;
        draw({ restoreFocusSel: '[data-space-files-toggle]' });
        return;
      }
      const mountBtn = e.target.closest && e.target.closest('[data-space-mount]');
      if (mountBtn) {
        const nextMount = mountBtn.dataset.spaceMount || null;
        if (nextMount && nextMount !== state.spaceMount) {
          state.spaceMount = nextMount;
          state.spaceDrill = null;
          state.showAllFiles = false;
          draw({ restoreFocusSel: `[data-space-mount="${CSS.escape(nextMount)}"]` });
        }
        return;
      }
      const zoomBtn = e.target.closest && e.target.closest('[data-tmap-zoom]');
      if (zoomBtn) {
        const key = zoomBtn.dataset.tmapZoom || null;
        if (key) {
          state.spaceDrill = key;
          draw({ restoreFocusSel: '[data-tmap-back]' });
        }
        return;
      }
      if (e.target.closest && e.target.closest('[data-tmap-back]')) {
        const prev = state.spaceDrill;
        state.spaceDrill = null;
        draw({ restoreFocusSel: prev ? `[data-tmap-zoom="${CSS.escape(prev)}"]` : '[data-tmap-root] button' });
        return;
      }
      const copyBtn = e.target.closest && e.target.closest('[data-copy-cmd]');
      if (copyBtn) {
        const cmd = copyBtn.dataset.copyCmd || '';
        if (cmd && navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
          navigator.clipboard.writeText(cmd).catch(() => {});
        }
      }
    });

    el.addEventListener('keydown', e => {
      if (e.key === 'Escape' && state.spaceDrill) {
        const prev = state.spaceDrill;
        state.spaceDrill = null;
        draw({ restoreFocusSel: `[data-tmap-zoom="${CSS.escape(prev)}"]` });
      }
    });

    // Draw usable loading shell immediately before awaiting /api/system or fonts.
    draw();
    await loadSnapshot();
    draw();
    document.fonts?.ready.then(() => {
      if (el.isConnected) C.utbStatusTips(el);
    });
  };

  S.mount('system-network', renderSystem);
  S.mount('system-machine', renderMachine);
})();
