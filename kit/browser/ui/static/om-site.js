// The site adapter (BUILD-FIDELITY 1.4): the only code this template adds to the carried files. It draws the shared top bar from
// page state, mounts the kit's own components where a page declares them, and binds the kit's behaviour once on the page root.
//
// Values pass the validators here before reaching the carried helpers, which escape text themselves.
// Use C.raw() for helper output passed to another helper. The nodes function turns markup into elements.
(() => {
  'use strict';
  const C = window.CEUI;
  const clock = new Intl.DateTimeFormat('en-GB', {
    hour: '2-digit', minute: '2-digit', hour12: false, timeZone: 'Asia/Shanghai',
  });
  const day = new Intl.DateTimeFormat('en-CA', {
    year: 'numeric', month: '2-digit', day: '2-digit', timeZone: 'Asia/Shanghai',
  });
  const csrf = (document.querySelector('meta[name="om-csrf"]') || {}).content || '';

  // ---- validators: the only way a value reaches a helper ----
  const utcDate = (y, m0, d) => {
    const at = new Date(0);
    at.setUTCFullYear(y, m0, d);
    return at;
  };
  const isoDate = v => {
    if (typeof v !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(v)) return false;
    const [y, m, d] = v.split('-').map(Number);
    if (y < 1) return false;
    const at = utcDate(y, m - 1, d);
    return at.getUTCFullYear() === y && at.getUTCMonth() === m - 1 && at.getUTCDate() === d;
  };
  const today = () => {
    const v = day.format(new Date());
    if (!isoDate(v)) throw new RangeError('today is not a date');
    return v;
  };
  const plainText = (v, what) => {
    if (typeof v !== 'string' || v.length > 80) throw new TypeError(what + ' must be text of at most 80 characters');
    return v;
  };
  const flag = (v, what) => {
    if (v !== undefined && typeof v !== 'boolean') throw new TypeError(what + ' must be true or false');
    return v === true;
  };
  const pickerId = v => {
    if (typeof v !== 'string' || !/^[A-Za-z][A-Za-z0-9_-]{0,63}$/.test(v)) throw new TypeError('id must be letters, digits, - or _');
    return v;
  };
  const PICKER_ARGS = ['id', 'label', 'value', 'open', 'invalid', 'typed', 'disabled', 'help'];
  const pickerArgs = props => {
    if (!props || typeof props !== 'object' || Array.isArray(props)) throw new TypeError('datePicker takes an object');
    for (const k of Object.keys(props)) if (!PICKER_ARGS.includes(k)) throw new TypeError('datePicker has no argument ' + k);
    const value = props.value ?? '';
    if (value !== '' && !isoDate(value)) throw new TypeError('value must be empty or a date like 2026-12-03');
    return {
      id: pickerId(props.id), label: plainText(props.label ?? '', 'label'), value, open: flag(props.open, 'open'),
      invalid: plainText(props.invalid ?? '', 'invalid'), typed: plainText(props.typed ?? '', 'typed'),
      disabled: flag(props.disabled, 'disabled'), help: plainText(props.help ?? '', 'help'),
    };
  };
  const calArgs = d => {
    const { month, value } = d.dataset;
    if (!/^\d{4}-(0[1-9]|1[0-2])$/.test(month || '') || Number(month.slice(0, 4)) < 1) throw new TypeError('month must look like 2026-12');
    if ((value ?? '') !== '' && !isoDate(value)) throw new TypeError('value must be empty or a date like 2026-12-03');
    return [Number(month.slice(0, 4)), Number(month.slice(5)), value ?? '', today()];
  };
  const placeNames = new Set(C.PLACES.map(([key]) => key));
  const CONTROL_FRESH_MS = 15000;
  const kitIcon = name => typeof name === 'string' && /^[a-z][a-z0-9-]{0,31}$/.test(name)
    && document.getElementById('ic-' + name);
  const barArgs = state => {
    const active = placeNames.has(state.active) ? state.active : 'work';
    const base = {
      active,
      subject: state.subject ?? 'work-opt1',
      inbox: state.inbox,
      ...(state.live && { live: state.live }),
      ...(state.stopped ? { stopped: true } : {}),
    };
    if (state.working === null) {
      return {
        ...base,
        ...(state.fill ? { fill: state.fill } : {}),
        live: state.live ?? 'stale',
        status: state.status ?? 'not read',
        short: state.short ?? 'not read',
        long: state.long ?? 'Agents · not read',
        tone: state.tone,
      };
    }
    if (!Number.isSafeInteger(state.working) || state.working < 0) throw new TypeError('working must be a whole number, 0 or more');
    const time = clock.format(state.at);
    if (!/^\d{2}:\d{2}$/.test(time)) throw new RangeError('time is not hours and minutes');
    return {
      ...base, status: state.status ?? 'updated ' + time, tone: state.tone,
      short: state.working + ' working', long: 'Agents · ' + state.working + ' working',
    };
  };

  // The carried bar links its places to #/<place>; on the site they are these fixed local paths, never a value from a helper or a page.
  const ROUTES = { Work: '/', Browser: '/browser', Phone: '/phone' };
  const route = (link, routes) => {
    const label = link.textContent.trim();
    if (!Object.hasOwn(ROUTES, label)) throw new TypeError('the top bar has a link that is not a place: ' + label);
    if (routes && (!Object.hasOwn(routes, label) || routes[label] !== ROUTES[label])) { link.remove(); return; }
    link.setAttribute('href', ROUTES[label]);
  };

  // ---- top bar: the working count is the number of agent rows the Workboard's own read says are working ----
  const readBar = async signal => {
    const res = await fetch('/api/om?view=now', {
      method: 'GET', credentials: 'same-origin', cache: 'no-store', redirect: 'error', headers: { 'X-OM-CSRF': csrf }, signal,
    });
    if (!res.ok) throw new Error('read ' + res.status);
    const payload = await res.json();
    if (payload.ok !== true) throw new Error('Workboard read refused');
    const { extractBoardWorkState } = await import('./om-work-pages.js');
    const model = extractBoardWorkState(payload, null, Date.now());
    return {
      working: model.current && model.hasAgents ? model.workingAgents : null,
      inbox: model.inbox,
      ...(model.current ? {} : { live: 'stale', status: 'Stale read', tone: 'warn' }),
    };
  };

  // Routes without a board reader use the same board view as Dashboard, Agents, Releases and Steps.
  const workTabMounts = {
    'previews-page': 'previews',
    usage: 'usage',
    'system-network': 'system',
    'system-machine': 'system',
  };
  const readWorkTabs = async signal => {
    const [{ guardedGetJson }, { extractBoardWorkState }] = await Promise.all([
      import('./om-work-read.js'), import('./om-work-pages.js'),
    ]);
    const payload = await guardedGetJson('/api/om?view=board', csrf, signal);
    return extractBoardWorkState(payload?.ok === true ? payload : null, null, Date.now()).tabs;
  };
  function patchWorkTabsInPlace(parent, active, tabs = {}, before = parent.firstChild) {
    const old = parent.querySelector(':scope > .sub-bar.d10-tabs');
    const counts = { ...tabs, agents: tabs.agents === undefined ? undefined : Number(tabs.agents) };
    const fragment = nodes(C.wbTabs(active, { live: true, counts, stepsWaiting: parseInt(counts.steps, 10) > 0 }));
    const nav = fragment.firstElementChild;
    if (old?.isEqualNode(nav)) return;
    const focused = old?.contains(document.activeElement) ? document.activeElement.dataset.focusId : null;
    if (old) old.replaceWith(fragment);
    else parent.insertBefore(fragment, before);
    if (focused) {
      [...nav.querySelectorAll('[data-focus-id]')].find(link => link.dataset.focusId === focused)?.focus({ preventScroll: true });
    }
  }
  const lastBar = new WeakMap();
  const pageStatus = new WeakMap();
  const pageControl = new WeakMap();
  const pageControlApi = new WeakMap();
  const pageBoardRefresh = new WeakMap();
  const pageBoardEnabled = new WeakSet();
  const pageStopped = new WeakMap();
  const sharedInbox = new WeakMap();
  const isClippedBarStatus = span => Boolean(
    span?.matches('.utb-status > span') && span.getClientRects().length
    && span.scrollWidth > span.clientWidth + 1 && getComputedStyle(span).textOverflow === 'ellipsis',
  );
  const syncBarStatusTip = bar => {
    const span = bar.querySelector('.utb-status > span');
    if (!span) return;
    const tip = isClippedBarStatus(span) ? span.textContent.trim() : '';
    if (tip) {
      if (span.getAttribute('data-tip') !== tip) span.setAttribute('data-tip', tip);
    } else span.removeAttribute('data-tip');
  };
  const watchBarStatus = (element, signal) => {
    document.fonts?.ready.then(() => {
      if (!signal?.aborted && element.isConnected) syncBarStatusTip(element);
    });
    if (typeof ResizeObserver === 'function') {
      const resize = new ResizeObserver(() => {
        if (element.isConnected) syncBarStatusTip(element);
        else resize.disconnect();
      });
      resize.observe(element);
      signal?.addEventListener('abort', () => resize.disconnect(), { once: true });
    }
  };
  const drawBar = (page, state, signal, controlOnly = false) => {
    const prevBar = lastBar.get(page);
    const nextState = state.preserveInbox && state.inbox === undefined && prevBar?.inbox !== undefined
      ? { ...state, inbox: prevBar.inbox }
      : state;
    lastBar.set(page, nextState);
    const control = pageControl.get(page);
    const stopped = control?.state?.stopped === true || pageStopped.get(page) === true;
    const args = barArgs({
      ...nextState,
      active: page.dataset.cePlace,
      ...pageStatus.get(page),
      ...(nextState.live ? { live: nextState.live, status: nextState.status, tone: nextState.tone } : {}),
      ...(control?.failed ? { status: 'Control result unavailable', tone: 'warn' } : {}),
      ...(stopped ? { status: 'Stopped', tone: 'danger', live: 'live', stopped } : {}),
    });
    const bar = nodes(C.topBar(args)), old = page.querySelector(':scope > .utb');
    const hitRoot = page.closest('[data-page-root]') || page;
    if (old) {
      const selectors = controlOnly ? ['.utb-status', '.utb-ctl-main'] : ['.utb-status', '.utb-ctl-main', '.utb-inbox'];
      for (const selector of selectors) {
        const current = old.querySelector(selector), next = bar.querySelector(selector);
        if (!current || !next || current.isEqualNode(next)) continue;
        for (const attribute of ['aria-label', 'aria-busy', 'data-inbox-count']) {
          if (next.hasAttribute(attribute)) current.setAttribute(attribute, next.getAttribute(attribute));
          else current.removeAttribute(attribute);
        }
        if (selector === '.utb-ctl-main' && current.className !== next.className) current.className = next.className;
        if (selector === '.utb-status') {
          const currentText = current.lastElementChild, nextText = next.lastElementChild;
          if (currentText?.matches('span') && nextText?.matches('span') && currentText.textContent === nextText.textContent) {
            // Refresh the status icons while keeping the tooltip anchored to the text span.
            nextText.remove();
            while (current.firstChild !== currentText) current.firstChild.remove();
            currentText.before(...next.childNodes);
            continue;
          }
        }
        current.replaceChildren(...next.childNodes);
      }
      if (!controlOnly) {
        const inbox = bar.firstElementChild.dataset.inboxData;
        if (inbox) old.dataset.inboxData = inbox;
        else delete old.dataset.inboxData;
        const browserCount = old.querySelector('[data-browser-working-count]');
        if (browserCount) browserCount.textContent = args.long;
        sharedInbox.get(page)?.(nextState.inbox);
      }
      if (control) {
        const current = old.querySelector('.utb-stop');
        const next = bar.querySelector('.utb-stop');
        if (!control.state) current?.remove();
        else {
          next.disabled = control.pending || !control.state.available;
          if (!current) old.querySelector('.utb-more').closest('.t-sel-wrap').before(next);
          else {
            if (current.getAttribute('aria-label') !== next.getAttribute('aria-label')) {
              current.setAttribute('aria-label', next.getAttribute('aria-label'));
              current.className = next.className;
              current.replaceChildren(...next.childNodes);
            }
            current.disabled = next.disabled;
          }
        }
      }
      syncBarStatusTip(old);
      C.hitCells(hitRoot);
      if (signal) watchBarStatus(old, signal);
      return;
    }
    const routes = page.dataset.ceRoutes ? JSON.parse(page.dataset.ceRoutes) : null;
    for (const link of bar.querySelectorAll('.utb-nav .utb-link')) route(link, routes);
    const skip = page.querySelector(':scope > [data-page-skip]');
    const element = bar.firstElementChild;
    if (skip) skip.after(bar);
    else page.prepend(bar);
    syncBarStatusTip(element);
    C.hitCells(hitRoot);
    watchBarStatus(element, signal);
  };
  const setStatus = (scope, { subject, status, tone = 'ok', live }) => {
    const page = scope.closest('[data-page-root] > .page');
    if (!page) return;
    if (!kitIcon(subject) || !['ok', 'warn', 'danger'].includes(tone)
      || (live !== undefined && !['live', 'busy', 'stale'].includes(live))) {
      throw new TypeError('unsupported page status');
    }
    pageStatus.set(page, { subject, status: plainText(status, 'status'), tone, ...(live && { live }) });
    if (lastBar.has(page)) drawBar(page, lastBar.get(page));
  };
  const setStopped = (scope, stopped) => {
    const page = pageFor(scope);
    if (!page) return;
    if (typeof stopped !== 'boolean') throw new TypeError('stopped must be true or false');
    if (stopped) pageStopped.set(page, true);
    else pageStopped.delete(page);
    if (lastBar.has(page)) drawBar(page, lastBar.get(page), undefined, true);
  };

  const placeMenu = (page, signal) => {
    const picker = page.querySelector('.utb-place');
    const navigation = page.querySelector('.utb-nav');
    navigation.id = 'om-primary-pages';
    picker.setAttribute('aria-controls', navigation.id);
    const setOpen = open => {
      navigation.toggleAttribute('data-place-menu', open);
      picker.setAttribute('aria-expanded', String(open));
    };
    setOpen(navigation.hasAttribute('data-place-menu'));
    picker.addEventListener('click', () => {
      const open = !navigation.hasAttribute('data-place-menu');
      if (open) closeMoreMenu(page);
      setOpen(open);
      if (open) (navigation.querySelector('[aria-current]') || navigation.querySelector('a'))?.focus();
    }, { signal });
    page.addEventListener('keydown', event => {
      if (event.key === 'Escape' && navigation.hasAttribute('data-place-menu')) {
        setOpen(false);
        picker.focus();
      }
    }, { signal });
    document.addEventListener('pointerdown', event => {
      if (!picker.contains(event.target) && !navigation.contains(event.target)) setOpen(false);
    }, { signal });
  };

  const bindSharedInbox = async (page, signal) => {
    const { openWorkInbox, closeWorkInbox } = await import('./om-work-pages.js');
    if (signal.aborted) return;
    const bar = page.querySelector('.utb');
    const button = bar.querySelector('.utb-inbox');
    const sync = inbox => {
      if (inbox?.coverage === 'unavailable' && !inbox.cards.length && !inbox.posts.length) {
        button.setAttribute('aria-label', 'Needs you count unknown');
        button.setAttribute('data-inbox-count', '—');
      }
      if (button.getAttribute('aria-expanded') === 'true') openWorkInbox(page, inbox, { focus: false });
    };
    sharedInbox.set(page, sync);
    sync(lastBar.get(page).inbox);
    button.addEventListener('click', () => {
      if (!closeWorkInbox(page)) openWorkInbox(page, lastBar.get(page).inbox);
    }, { signal });
    bar.addEventListener('click', event => {
      if (event.target.closest?.('[data-inbox] [data-inbox-toggle]')) {
        closeWorkInbox(page, { restoreFocus: true });
      }
    }, { signal });
    bar.addEventListener('keydown', event => {
      if (event.key === 'Escape') closeWorkInbox(page, { restoreFocus: true });
    }, { signal });
    document.addEventListener('pointerdown', event => {
      if (!bar.contains(event.target)) closeWorkInbox(page);
    }, { signal });
    signal.addEventListener('abort', () => {
      sharedInbox.delete(page);
      closeWorkInbox(page);
    }, { once: true });
  };

  const bindControl = (page, signal, { active = true } = {}) => {
    const bar = page.querySelector('.utb');
    const toggle = bar.querySelector('.utb-ctl-dd');
    const split = toggle.parentElement;
    split.classList.add('t-sel-wrap');
    const button = bar.querySelector('.utb-ctl-main');
    const places = [...bar.querySelectorAll('.utb-link')];
    const browser = places.find(link => link.textContent.trim() === 'Browser');
    const agents = document.createElement('a');
    agents.setAttribute('href', '/agents');
    agents.className = button.className;
    agents.setAttribute('aria-label', button.getAttribute('aria-label'));
    agents.append(...button.childNodes);
    button.replaceWith(agents);
    const control = {
      active: Boolean(active),
      visit: 0,
      proved: false,
      provedAt: null,
      provedVisit: -1,
      fence: 0,
      epoch: -Infinity,
      sample: -Infinity,
      state: null,
      pending: false,
      request: null,
      requestVisit: -1,
      requestFence: -1,
      failed: false,
    };
    pageControl.set(page, control);
    const draw = () => {
      if (signal.aborted || pageControl.get(page) !== control) return;
      drawBar(page, lastBar.get(page), undefined, true);
    };
    draw();

    const close = (focus = false) => {
      bar.querySelector('[data-control-menu]')?.remove();
      toggle.setAttribute('aria-expanded', 'false');
      toggle.removeAttribute('aria-controls');
      if (focus && toggle.isConnected) toggle.focus();
    };
    const isProven = () => control.active && control.proved && control.provedVisit === control.visit;
    const isFresh = () => isProven() && control.provedAt !== null && performance.now() - control.provedAt < CONTROL_FRESH_MS;
    const invalidateControl = (failed = false) => {
      control.proved = false;
      control.provedAt = null;
      control.provedVisit = -1;
      control.state = null;
      control.failed = Boolean(failed);
    };
    const requestDoc = async (path, method, requestSignal) => {
      const headers = { 'X-OM-CSRF': csrf };
      const init = {
        method, credentials: 'same-origin', cache: 'no-store', redirect: 'error',
        headers, signal: requestSignal,
      };
      const response = await fetch(path, init);
      if (!response.ok) throw new Error('control read ' + response.status);
      return response.json();
    };
    const parseControl = doc => {
      const state = doc?.stop_control;
      const stopState = doc?.ok === true && typeof state?.available === 'boolean' && typeof state.stopped === 'boolean'
        ? state : null;
      return { stopState };
    };
    const applyControlDoc = (doc, fromVisit, { fresh = true } = {}) => {
      if (fromVisit !== control.visit || !control.active || doc?.ok !== true) return false;
      const nextEpoch = typeof doc?.status?.control?.epoch === 'number' ? doc.status.control.epoch : null;
      const nextSample = typeof doc?.status_sample === 'number' ? doc.status_sample : null;
      if (nextEpoch !== null) {
        if (nextEpoch < control.epoch) return false;
        if (nextEpoch === control.epoch && nextSample !== null && nextSample < control.sample) return false;
        if (nextEpoch > control.epoch) control.sample = -Infinity;
        control.epoch = nextEpoch;
      } else if (nextSample !== null && nextSample < control.sample) {
        return false;
      }
      if (nextSample !== null) control.sample = nextSample;
      const parsed = parseControl(doc);
      control.proved = true;
      control.provedVisit = fromVisit;
      control.provedAt = fresh ? performance.now() : null;
      control.state = parsed.stopState;
      return true;
    };
    const refresh = async () => {
      if (!csrf || signal.aborted || !control.active || control.pending) return;
      if (control.request) {
        if (control.requestVisit === control.visit && control.requestFence === control.fence) return;
        control.request.abort();
        control.request = null;
      }
      const fromVisit = control.visit;
      const fromFence = control.fence;
      const read = new AbortController();
      control.request = read;
      control.requestVisit = fromVisit;
      control.requestFence = fromFence;
      try {
        const doc = await requestDoc('/api/status', 'GET', read.signal);
        if (!signal.aborted && !read.signal.aborted && fromVisit === control.visit && fromFence === control.fence) {
          if (applyControlDoc(doc, fromVisit)) {
            control.failed = false;
          } else if (doc?.ok !== true) {
            invalidateControl(false);
          }
        }
      } catch {
        if (!signal.aborted && !read.signal.aborted && fromVisit === control.visit && fromFence === control.fence) {
          invalidateControl(false);
        }
      } finally {
        if (control.request === read) {
          control.request = null;
          if (!signal.aborted && fromVisit === control.visit) draw();
        }
      }
    };
    const markStale = () => {
      control.provedAt = null;
      control.fence++;
    };
    const setControlActive = enabled => {
      const next = Boolean(enabled);
      if (!next) {
        if (!control.active && !control.request && !control.proved && !control.failed) return;
        control.active = false;
        control.visit++;
        close();
        closeMoreMenu(page);
        control.request?.abort();
        control.request = null;
        control.pending = false;
        invalidateControl(false);
        draw();
        return;
      }
      if (control.active) return;
      control.active = true;
      draw();
    };
    window.addEventListener('blur', markStale, { signal });
    window.addEventListener('focus', () => {
      if (control.active && !signal.aborted && !control.pending && page.isConnected) refresh();
    }, { signal });
    document.addEventListener('visibilitychange', () => {
      if (document.hidden || document.visibilityState === 'hidden') markStale();
    }, { signal });
    bar.addEventListener('click', async event => {
      const target = event.target.closest?.('button');
      if (target === toggle) {
        if (toggle.getAttribute('aria-expanded') === 'true') { close(true); return; }
        closeMoreMenu(page);
        closeOtherBarMenus(page);
        const menu = nodes(`<div class="menu" id="om-control-menu" data-control-menu role="menu" aria-label="Control">
          <a class="menu-item" role="menuitem">${C.ic('agents', 'ic-sm')}<span>Agents</span></a>
          <a class="menu-item" role="menuitem">${C.ic('globe', 'ic-sm')}<span>Browser controls</span></a>
        </div>`).firstElementChild;
        const links = menu.querySelectorAll('[role="menuitem"]');
        links[0].setAttribute('href', '/agents');
        links[links.length - 1].setAttribute('href', browser?.getAttribute('href') || '/browser');
        split.append(menu);
        toggle.setAttribute('aria-controls', 'om-control-menu');
        toggle.setAttribute('aria-expanded', 'true');
        links[0].focus();
        return;
      }
      if (!target?.matches('.utb-stop') || !isProven() || !control.state?.available || control.pending) return;
      close();
      const fromVisit = control.visit;
      const origStopped = control.state.stopped;
      const action = origStopped ? 'resume' : 'stop';
      control.request?.abort();
      const pending = new AbortController();
      control.request = pending;
      control.requestVisit = fromVisit;
      control.requestFence = control.fence;
      control.pending = true;
      draw();
      try {
        if (action === 'resume' || !isFresh()) {
          const readFence = control.fence;
          const freshDoc = await requestDoc('/api/status', 'GET', pending.signal);
          if (signal.aborted || pending.signal.aborted || fromVisit !== control.visit) return;
          if (readFence !== control.fence) return;
          const applied = applyControlDoc(freshDoc, fromVisit);
          if (!applied) {
            if (freshDoc?.ok !== true) invalidateControl(true);
            return;
          }
          if (!isFresh() || !control.state?.available || control.state.stopped !== origStopped) {
            control.failed = false;
            return;
          }
        }
        if (signal.aborted || pending.signal.aborted || fromVisit !== control.visit) return;
        const writeFence = control.fence;
        let postDoc = null;
        let postFailed = false;
        try {
          postDoc = await requestDoc('/api/control/' + action, 'POST', pending.signal);
        } catch {
          postFailed = true;
        }
        if (signal.aborted || pending.signal.aborted || fromVisit !== control.visit) return;
        if (!postFailed) {
          const applied = applyControlDoc(postDoc, fromVisit, {
            fresh: writeFence === control.fence,
          });
          const parsed = parseControl(postDoc);
          if (!applied || parsed.stopState === null) {
            invalidateControl(true);
          } else {
            control.failed = parsed.stopState.stopped !== (action === 'stop');
          }
        } else {
          invalidateControl(true);
          draw();
          const readFence = control.fence;
          const statusDoc = await requestDoc('/api/status', 'GET', pending.signal);
          if (signal.aborted || pending.signal.aborted || fromVisit !== control.visit) return;
          if (statusDoc?.ok !== true) {
            invalidateControl(true);
            return;
          }
          let applied = false;
          if (readFence === control.fence) {
            applied = applyControlDoc(statusDoc, fromVisit, { fresh: writeFence === control.fence });
          }
          if (!applied) {
            invalidateControl(true);
            return;
          }
          control.failed = true;
        }
      } catch {
        if (!signal.aborted && !pending.signal.aborted && fromVisit === control.visit) {
          invalidateControl(true);
        }
      } finally {
        if (control.request === pending) {
          control.request = null;
          control.pending = false;
          if (!signal.aborted && fromVisit === control.visit) draw();
        }
      }
    }, { signal });
    bar.addEventListener('keydown', event => {
      if (!split.contains(event.target) || toggle.getAttribute('aria-expanded') !== 'true') return;
      if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); close(true); }
      const items = [...split.querySelectorAll('[role="menuitem"]')];
      const index = items.indexOf(document.activeElement);
      if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
        event.preventDefault();
        items[(index + items.length + (event.key === 'ArrowDown' ? 1 : -1)) % items.length].focus();
      }
    }, { signal });
    document.addEventListener('pointerdown', event => {
      if (!split.contains(event.target)) close();
    }, { signal });
    bar.addEventListener('focusout', event => {
      if (event.relatedTarget && !split.contains(event.relatedTarget)) close();
    }, { signal });
    window.addEventListener('pagehide', () => {
      setControlActive(false);
    }, { signal });
    signal.addEventListener('abort', () => {
      control.active = false;
      control.visit++;
      control.request?.abort();
      control.request = null;
      close();
    }, { once: true });
    return { refresh, setActive: setControlActive };
  };

  // ---- shared More menu (D44 / 1.A-menu, #851 slice 1): functional navigation destinations only ----
  const moreState = new WeakMap();
  const pageFor = scope => (scope?.matches?.('[data-page-root] > .page') ? scope : scope?.closest?.('[data-page-root] > .page')) || null;
  const moreEntry = page => {
    let entry = moreState.get(page);
    if (!entry) {
      entry = { extras: null };
      moreState.set(page, entry);
    }
    return entry;
  };
  const moreDestinations = page => {
    const primary = [
      { key: 'system', label: 'System', icon: 'sys', href: '/system/' + C.deployment.dev },
      { key: 'previews', label: 'Previews', icon: 'prev', href: '/previews' },
      { key: 'files', label: 'Files', icon: 'file', href: '/files' },
      { key: 'passwords', label: 'Passwords', icon: 'key', href: '/passwords/sign-ins' },
    ];
    const secondary = [
      { key: 'machine', label: 'Machine', icon: 'usage', href: '/system/machine' },
    ];
    return { primary, secondary };
  };
  const moreItemElement = item => {
    const link = document.createElement('a');
    link.className = 'menu-item';
    link.setAttribute('role', 'menuitem');
    link.dataset.moreKey = item.key;
    link.setAttribute('href', item.href);
    link.append(nodes(C.ic(item.icon, 'ic-sm')));
    const label = document.createElement('span');
    label.textContent = item.label;
    link.append(label);
    return link;
  };
  const setMoreExtras = (scope, extras) => {
    const page = pageFor(scope);
    if (!page) return;
    const entry = moreEntry(page);
    if (!extras || !(extras.element instanceof HTMLElement)) {
      entry.extras = null;
      return;
    }
    entry.extras = { label: plainText(extras.label ?? '', 'label'), element: extras.element };
  };
  const buildMoreLinks = scope => {
    const page = pageFor(scope);
    const frag = document.createDocumentFragment();
    if (!page) return frag;
    const { primary, secondary } = moreDestinations(page);
    for (const it of primary) frag.append(moreItemElement(it));
    if (secondary.length) {
      const sep = document.createElement('div');
      sep.className = 'menu-sep';
      sep.setAttribute('role', 'separator');
      frag.append(sep);
      for (const it of secondary) frag.append(moreItemElement(it));
    }
    return frag;
  };
  const closeOtherBarMenus = page => {
    const bar = page?.querySelector(':scope > .utb');
    if (!bar) return;
    const nav = bar.querySelector('.utb-nav[data-place-menu]');
    if (nav) nav.removeAttribute('data-place-menu');
    const placeMenuEl = bar.querySelector('[data-place-menu]');
    if (placeMenuEl && placeMenuEl !== nav) placeMenuEl.hidden = true;
    const placeBtn = bar.querySelector('.utb-place');
    if (placeBtn && placeBtn.getAttribute('aria-expanded') === 'true') placeBtn.setAttribute('aria-expanded', 'false');
    const inbox = bar.querySelector('[data-inbox]');
    if (inbox) inbox.remove();
    const inboxBtn = bar.querySelector('.utb-inbox');
    if (inboxBtn && inboxBtn.getAttribute('aria-expanded') === 'true') inboxBtn.setAttribute('aria-expanded', 'false');
    bar.querySelector('[data-control-menu]')?.remove();
    const control = bar.querySelector('.utb-ctl-dd[aria-expanded="true"]');
    control?.setAttribute('aria-expanded', 'false');
    control?.removeAttribute('aria-controls');
  };
  const closeMoreMenu = (scope, { restoreFocus = false } = {}) => {
    const page = pageFor(scope);
    const bar = page?.querySelector(':scope > .utb');
    const btn = bar?.querySelector('.utb-more:not(#more-toggle)');
    const menu = bar?.querySelector('.utb-menu[data-om-more-menu]');
    if (!menu) return false;
    const entry = moreEntry(page);
    if (entry.extras && entry.extras.element && menu.contains(entry.extras.element)) {
      entry.extras.element.hidden = true;
      btn?.closest('.t-sel-wrap')?.append(entry.extras.element);
    }
    menu.remove();
    if (btn) {
      btn.setAttribute('aria-expanded', 'false');
      if (restoreFocus) btn.focus({ preventScroll: true });
    }
    return true;
  };
  const openMoreMenu = (page, { focusFirst = false } = {}) => {
    const bar = page?.querySelector(':scope > .utb');
    const btn = bar?.querySelector('.utb-more:not(#more-toggle)');
    const wrap = btn?.closest('.t-sel-wrap');
    if (!bar || !btn || !wrap) return;
    closeOtherBarMenus(page);
    const existing = wrap.querySelector('.utb-menu[data-om-more-menu]');
    if (existing) existing.remove();
    const menu = document.createElement('div');
    menu.className = 'menu utb-menu';
    menu.id = 'om-more-menu';
    menu.setAttribute('role', 'menu');
    menu.setAttribute('aria-label', 'More');
    menu.setAttribute('data-om-more-menu', '');
    menu.append(buildMoreLinks(page));
    const entry = moreEntry(page);
    if (entry.extras && entry.extras.element) {
      const sep = document.createElement('div');
      sep.className = 'menu-sep';
      sep.setAttribute('role', 'separator');
      menu.append(sep);
      if (entry.extras.label) {
        const heading = document.createElement('span');
        heading.className = 'eyebrow';
        heading.textContent = entry.extras.label;
        menu.append(heading);
      }
      entry.extras.element.hidden = false;
      menu.append(entry.extras.element);
    }
    wrap.append(menu);
    btn.setAttribute('aria-controls', menu.id);
    btn.setAttribute('aria-expanded', 'true');
    if (focusFirst) menu.querySelector('a.menu-item, button:not(:disabled)')?.focus({ preventScroll: true });
  };
  const bindMoreMenu = (page, signal) => {
    let tabbingOut = false;
    const isFromMore = (wrap, event) => {
      if (!wrap) return false;
      const target = event?.target instanceof Node ? event.target : null;
      const active = document.activeElement;
      return Boolean((target && wrap.contains(target)) || (active && wrap.contains(active)));
    };
    page.addEventListener('click', event => {
      const target = event.target.closest ? event.target : event.target.parentElement;
      const btn = target?.closest('.utb .utb-more:not(#more-toggle)');
      if (!btn || btn.closest('.page') !== page) return;
      if (page.querySelector(':scope > .utb .utb-menu[data-om-more-menu]')) {
        closeMoreMenu(page);
      } else {
        openMoreMenu(page, { focusFirst: event.detail === 0 });
      }
    }, { signal });
    // Escape pressed outside the More menu/trigger closes silently without stealing focus or consuming Escape.
    document.addEventListener('keydown', event => {
      if (!page.isConnected) return;
      if (event.key === 'Tab') {
        tabbingOut = true;
        queueMicrotask(() => { tabbingOut = false; });
        return;
      }
      if (event.key !== 'Escape') return;
      const menu = page.querySelector(':scope > .utb .utb-menu[data-om-more-menu]');
      if (!menu) return;
      const wrap = menu.closest('.t-sel-wrap');
      if (!isFromMore(wrap, event)) {
        closeMoreMenu(page, { restoreFocus: false });
      }
    }, { capture: true, signal });
    page.addEventListener('keydown', event => {
      const menu = page.querySelector(':scope > .utb .utb-menu[data-om-more-menu]');
      if (!menu) return;
      const wrap = menu.closest('.t-sel-wrap');
      if (event.key === 'Escape') {
        if (isFromMore(wrap, event)) {
          event.preventDefault();
          event.stopPropagation();
          closeMoreMenu(page, { restoreFocus: true });
        }
        return;
      }
      if (!menu.contains(document.activeElement)) return;
      const items = [...menu.querySelectorAll('a.menu-item, button:not(:disabled)')];
      const idx = items.indexOf(document.activeElement);
      if (idx < 0 || !items.length) return;
      if (event.key === 'ArrowDown') {
        event.preventDefault();
        items[(idx + 1) % items.length].focus({ preventScroll: true });
      } else if (event.key === 'ArrowUp') {
        event.preventDefault();
        items[(idx - 1 + items.length) % items.length].focus({ preventScroll: true });
      } else if (event.key === 'Home') {
        event.preventDefault();
        items[0].focus({ preventScroll: true });
      } else if (event.key === 'End') {
        event.preventDefault();
        items[items.length - 1].focus({ preventScroll: true });
      }
    }, { signal });
    document.addEventListener('focusin', event => {
      if (!page.isConnected) return;
      const menu = page.querySelector(':scope > .utb .utb-menu[data-om-more-menu]');
      if (!menu) return;
      const wrap = menu.closest('.t-sel-wrap');
      const target = event.target instanceof Node ? event.target : null;
      if (wrap && target && !wrap.contains(target)) {
        closeMoreMenu(page, { restoreFocus: false });
      }
    }, { signal });
    page.addEventListener('focusout', event => {
      const menu = page.querySelector(':scope > .utb .utb-menu[data-om-more-menu]');
      if (!menu || event.relatedTarget !== null || !tabbingOut) return;
      queueMicrotask(() => {
        if (signal.aborted) return;
        const curMenu = page.querySelector(':scope > .utb .utb-menu[data-om-more-menu]');
        const curWrap = curMenu?.closest('.t-sel-wrap');
        if (curWrap && !curWrap.contains(document.activeElement)) {
          closeMoreMenu(page, { restoreFocus: false });
        }
      });
    }, { signal });
    document.addEventListener('pointerdown', event => {
      tabbingOut = false;
      if (!page.isConnected) return;
      const menu = page.querySelector(':scope > .utb .utb-menu[data-om-more-menu]');
      if (!menu) return;
      const wrap = menu.closest('.t-sel-wrap');
      if (wrap && !wrap.contains(event.target)) closeMoreMenu(page);
    }, { signal });
    signal.addEventListener('abort', () => closeMoreMenu(page), { once: true });
  };

  // ---- components a page declares: <div data-om-mount="datePicker" data-om-props='{"id":"d","label":"Date"}'> ----
  const place = d => {
    const cal = d.querySelector('.t-date-cal');
    const [y, m, sel, now] = calArgs(d);
    if (y >= 1000) {
      cal.replaceChildren(nodes(C.dateCal(y, m, sel, now)));
      return;
    }
    // Proleptic Gregorian calendars repeat identically every 400 years; shifting early years (<1000) into a 4-digit
    // equivalent year lets carried C.dateCal produce exact weekdays, leap days, aria-labels and roving tabindex without
    // editing om-ui.js, while avoiding any collision with today's year.
    const nowYear = Number(now.slice(0, 4));
    const calY = y + (y + 2000 === nowYear ? 2400 : 2000);
    const padY = String(y).padStart(4, '0');
    const selForCal = sel && Number(sel.slice(0, 4)) === y ? String(calY) + sel.slice(4) : '';
    const nowForCal = nowYear === y ? String(calY) + now.slice(4) : now;
    cal.replaceChildren(nodes(C.dateCal(calY, m, selForCal, nowForCal)));
    const monthLabel = `${C.MON[m - 1]} ${padY}`;
    const title = cal.querySelector('.t-date-title');
    if (title) title.textContent = monthLabel;
    const grid = cal.querySelector('.t-date-grid');
    if (grid) grid.setAttribute('aria-label', monthLabel);
    const prefix = String(calY) + '-';
    for (const btn of cal.querySelectorAll('.t-date-grid [data-t-date-day]')) {
      const dayVal = btn.dataset.tDateDay || '';
      if (dayVal.startsWith(prefix)) btn.dataset.tDateDay = padY + dayVal.slice(prefix.length - 1);
    }
    if (nowForCal !== now) {
      const todayBtn = cal.querySelector(`.t-date-ft [data-t-date-day="${nowForCal}"]`);
      if (todayBtn) todayBtn.dataset.tDateDay = now;
    }
  };
  const thisMonth = () => today().slice(0, 7);
  const mountDates = scope => {
    for (const el of [...scope.querySelectorAll('[data-om-mount="datePicker"]')]) {
      const { help, ...args } = pickerArgs(JSON.parse(el.dataset.ceProps || '{}'));
      const fragment = nodes(C.datePicker(args));
      if (help) {
        const field = fragment.firstElementChild, description = document.createElement('span');
        description.className = 't-date-help';
        description.id = args.id + '-help';
        description.textContent = help;
        description.hidden = Boolean(args.invalid);
        field.append(description);
        if (!description.hidden) field.querySelector('.t-date-input').setAttribute('aria-describedby', description.id);
      }
      el.replaceWith(fragment);
    }
    for (const d of scope.querySelectorAll('[data-t-date]')) {
      // the carried helper opens an empty picker on its own fixed month (and omits leading zeros for years < 1000)
      d.dataset.month = d.dataset.value ? d.dataset.value.slice(0, 7) : thisMonth();
      place(d);
      // the value lives in data-value; the page carries no native date input
      for (const native of d.querySelectorAll('.t-date-native')) native.remove();
    }
  };

  const components = new Map();
  const mounted = new WeakSet();
  const mountComponents = scope => {
    const results = [];
    for (const element of scope.querySelectorAll('[data-om-mount]')) {
      const render = components.get(element.dataset.ceMount);
      if (!render || mounted.has(element)) continue;
      mounted.add(element);
      results.push(render(element));
    }
    return Promise.all(results);
  };
  const mount = (nameOrScope, render) => {
    if (typeof nameOrScope !== 'string') {
      mountDates(nameOrScope);
      return mountComponents(nameOrScope);
    }
    if (!/^[a-z][a-z0-9-]{0,63}$/.test(nameOrScope) || typeof render !== 'function' || components.has(nameOrScope)) {
      throw new TypeError('mount requires a unique component name and a function');
    }
    components.set(nameOrScope, render);
  };

  // ---- the date picker's behaviour, delegated from the page root ----
  const iso = (y, m, d) => `${String(y).padStart(4, '0')}-${String(m).padStart(2, '0')}-${String(d).padStart(2, '0')}`;
  const setOpen = (d, open) => {
    d.querySelector('[data-t-date-toggle]').setAttribute('aria-expanded', String(open));
    d.querySelector('.t-date-cal').hidden = !open;
  };
  // While invalid, the input's description is the error message. Its help stays mounted for when the error clears.
  const clearInvalid = d => {
    if (!d.classList.contains('is-invalid')) return;
    d.classList.remove('is-invalid');
    const input = d.querySelector('.t-date-input');
    input.removeAttribute('aria-invalid');
    const msg = d.querySelector('.t-date-msg'), help = d.querySelector('.t-date-help');
    if (msg) msg.remove();
    if (help) {
      help.hidden = false;
      input.setAttribute('aria-describedby', help.id);
    } else input.removeAttribute('aria-describedby');
  };
  const setValue = (d, value) => {
    if (value !== '' && !isoDate(value)) throw new TypeError('value must be empty or a date like 2026-12-03');
    clearInvalid(d);
    d.dataset.value = value;
    d.dataset.month = value ? value.slice(0, 7) : thisMonth();
    d.querySelector('.t-date-input').value = value ? C.dShort(value) : 'All';
    d.querySelector('[data-t-date-clear]').hidden = !value;
    place(d);
    d.dispatchEvent(new CustomEvent('datechange', { bubbles: true, detail: { value } }));
  };
  // the calendar grid is one tab stop (roving tabindex); the arrows move the day, across months, and focus follows every redraw
  const STEPS = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -7, ArrowDown: 7 };
  const moved = (value, key) => {
    const [y, m, n] = value.split('-').map(Number), week = (utcDate(y, m - 1, n).getUTCDay() + 6) % 7;
    let by = null;
    if (Object.hasOwn(STEPS, key)) by = STEPS[key]; else if (key === 'Home') by = -week; else if (key === 'End') by = 6 - week;
    let at = null;
    if (by !== null) at = utcDate(y, m - 1, n + by);
    else if (key === 'PageUp' || key === 'PageDown') {
      const next = m - 1 + (key === 'PageUp' ? -1 : 1);
      at = utcDate(y, next, Math.min(n, utcDate(y, next + 1, 0).getUTCDate()));
    }
    if (!at) return null;
    const ny = at.getUTCFullYear();
    return ny >= 1 && ny <= 9999 ? iso(ny, at.getUTCMonth() + 1, at.getUTCDate()) : null;
  };
  const focusDay = (d, value) => {
    if (d.dataset.month !== value.slice(0, 7)) { d.dataset.month = value.slice(0, 7); place(d); }
    const buttons = [...d.querySelectorAll('.t-date-grid [data-t-date-day]')];
    for (const b of buttons) b.tabIndex = b.dataset.tDateDay === value ? 0 : -1;
    buttons.find(b => b.dataset.tDateDay === value).focus({ preventScroll: true });
  };
  const readTyped = (word, reference) => {
    word = word.trim();
    if (!word || /^all$/i.test(word)) return '';
    const found = /^([A-Za-z]{3})\s+(\d{1,2})$/.exec(word);
    const month = found ? C.MON.findIndex(n => n.toLowerCase() === found[1].toLowerCase()) : -1;
    if (month < 0) return null;
    const year = Number((isoDate(reference) ? reference : today()).slice(0, 4)), last = utcDate(year, month + 1, 0).getUTCDate();
    return +found[2] >= 1 && +found[2] <= last ? iso(year, month + 1, +found[2]) : null;
  };
  const refuse = (d, input) => {
    const id = pickerId(input.id);
    d.classList.add('is-invalid');
    input.setAttribute('aria-invalid', 'true');
    input.setAttribute('aria-describedby', id + '-msg');
    const help = d.querySelector('.t-date-help');
    if (help) help.hidden = true;
    if (!d.querySelector('.t-date-msg')) {
      d.append(nodes(`<span class="t-date-msg" id="${id}-msg">${C.sg('danger')}<span>Not a date. Try Dec 3.</span></span>`));
    }
  };
  const datePickerOn = (root, signal) => {
    const closeOthers = keep => { for (const d of root.querySelectorAll('[data-t-date]')) if (d !== keep) setOpen(d, false); };
    root.addEventListener('click', e => {
      const t = e.target.closest ? e.target : e.target.parentElement, d = t && t.closest('[data-t-date]');
      if (!d) { closeOthers(null); return; }
      closeOthers(d);
      if (d.classList.contains('is-disabled')) return;
      const dayBtn = t.closest('[data-t-date-day]'), nav = t.closest('[data-t-date-nav]');
      if (t.closest('[data-t-date-toggle]')) setOpen(d, d.querySelector('.t-date-cal').hidden);
      else if (dayBtn) { setValue(d, dayBtn.dataset.tDateDay); setOpen(d, false); d.querySelector('[data-t-date-toggle]').focus({ preventScroll: true }); }
      else if (t.closest('[data-t-date-clear]')) setValue(d, '');
      else if (nav) {
        const step = Number(nav.dataset.tDateNav);
        if (step !== 1 && step !== -1) throw new TypeError('a month arrow moves by one');
        const [y, m] = calArgs(d), at = utcDate(y, m - 1 + step, 1), ny = at.getUTCFullYear();
        if (ny < 1 || ny > 9999) return;
        d.dataset.month = iso(ny, at.getUTCMonth() + 1, 1).slice(0, 7);
        place(d);
        d.querySelector('[data-t-date-nav="' + step + '"]').focus({ preventScroll: true });
      }
    }, { signal });
    root.addEventListener('change', e => {
      const input = e.target.closest && e.target.closest('.t-date-input'), d = input && input.closest('[data-t-date]');
      if (!d) return;
      const value = readTyped(input.value, d.dataset.value);
      if (value === null) refuse(d, input); else setValue(d, value);
    }, { signal });
    root.addEventListener('keydown', e => {
      const t = e.target.closest ? e.target : null, d = t && t.closest('[data-t-date]');
      if (!d || d.querySelector('.t-date-cal').hidden) return;
      if (e.key === 'Escape') {
        setOpen(d, false);
        d.querySelector('[data-t-date-toggle]').focus({ preventScroll: true });
        return;
      }
      const cell = t.closest('.t-date-grid [data-t-date-day]'), to = cell && !e.ctrlKey && !e.altKey && !e.metaKey ? moved(cell.dataset.tDateDay, e.key) : null;
      if (to) { e.preventDefault(); focusDay(d, to); }
    }, { signal });
    // a range keeps its two ends in order: moving one past the other moves the other with it
    root.addEventListener('datechange', e => {
      const group = e.target.closest && e.target.closest('[data-date-range]');
      if (!group) return;
      const [from, to] = group.querySelectorAll('[data-t-date]'), a = from.dataset.value, b = to.dataset.value;
      if (a && b && a > b) setValue(e.target === from ? to : from, e.detail.value);
    }, { signal });
  };

  // ---- tooltip runtime (#852): one shared document renderer for validated data-tip producers ----
  const TIP_DELAY_MS = 300;
  const TIP_RELEASE_MS = 1500;
  const TIP_MAX_LEN = 512;
  const collapseTip = s => String(s || '').replace(/[\u0000-\u001f\u007f]+/g, ' ').replace(/\s+/g, ' ').trim();
  const cleanTip = raw => {
    if (typeof raw !== 'string') return '';
    const text = collapseTip(raw);
    return text && text.length <= TIP_MAX_LEN ? text : '';
  };
  const foldTip = s => collapseTip(s).toLowerCase();
  const visibleLabel = node => {
    if (!node || typeof node.childNodes === 'undefined') return '';
    const parts = [];
    const walk = current => {
      for (const child of current.childNodes) {
        if (child.nodeType === 3) {
          parts.push(child.nodeValue || '');
        } else if (child.nodeType === 1) {
          if (child.hidden || child.classList.contains('vh') || child.classList.contains('visually-hidden')) continue;
          const style = getComputedStyle(child);
          if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0'
              || (style.overflow === 'hidden' && (style.width === '0px' || style.height === '0px'))
              || (style.display !== 'contents' && child.isConnected && !child.getClientRects().length)) continue;
          walk(child);
        }
      }
    };
    walk(node);
    return foldTip(parts.join(' '));
  };
  const tipAddsInfo = (node, text) => {
    const tip = foldTip(text);
    if (!tip) return false;
    const shown = visibleLabel(node);
    return !shown || shown !== tip || isClippedBarStatus(node);
  };
  const isVisibleAnchor = el => {
    if (!el || !el.isConnected || el.closest?.('[inert]')) return false;
    if (!el.getClientRects().length) return false;
    if (typeof el.checkVisibility === 'function') {
      return el.checkVisibility({ checkVisibilityCSS: true, checkOpacity: true });
    }
    const style = getComputedStyle(el);
    return style.display !== 'none' && style.visibility !== 'hidden' && style.opacity !== '0';
  };
  const isIconOnlyToIc = el => {
    if (!el?.classList?.contains('to-ic')) return false;
    if (!el.matches('button:not(:disabled), a[href], [role="button"]:not([aria-disabled="true"])')) return false;
    if (!isVisibleAnchor(el)) return false;
    const lbl = el.querySelector(':scope > .lbl');
    return Boolean(lbl && !lbl.getClientRects().length && !visibleLabel(el));
  };
  const resolveTip = el => {
    if (!isVisibleAnchor(el)) return '';
    const raw = el.hasAttribute('data-tip')
      ? el.getAttribute('data-tip')
      : isIconOnlyToIc(el) ? el.getAttribute('aria-label') : '';
    const text = cleanTip(raw);
    return text && tipAddsInfo(el, text) ? text : '';
  };
  const isChartTapTarget = el => Boolean(
    el && el.nodeType === 1 && el.matches('.ship-col[data-tip][data-tip-tap]'),
  );
  const findTipTarget = (node, scope) => {
    let cur = node && node.nodeType === 1 ? node : node?.parentElement;
    while (cur && (!scope || scope.contains(cur))) {
      if (cur.hasAttribute('data-tip') || cur.classList.contains('to-ic')) {
        return resolveTip(cur) ? cur : null;
      }
      cur = cur.parentElement;
    }
    return null;
  };

  let tipRuntime = null;
  const createTipRuntime = () => {
    const controller = new AbortController();
    const { signal } = controller;
    const existingTip = document.getElementById('tip');
    const tipEl = existingTip || (() => {
      const node = document.createElement('div');
      node.className = 'tip';
      node.id = 'tip';
      node.setAttribute('role', 'tooltip');
      node.hidden = true;
      document.body.append(node);
      return node;
    })();
    const viewport = () => {
      const vv = window.visualViewport;
      const x = vv && Number.isFinite(vv.offsetLeft) ? vv.offsetLeft : 0;
      const y = vv && Number.isFinite(vv.offsetTop) ? vv.offsetTop : 0;
      const w = vv && vv.width > 0 ? vv.width : document.documentElement.getBoundingClientRect().width;
      const h = vv && vv.height > 0 ? vv.height : (window.innerHeight || document.documentElement.clientHeight);
      const scale = vv && vv.scale > 1 ? vv.scale : 1;
      return { x, y, w: Math.max(0, w), h: Math.max(0, h), scale };
    };

    let rootCount = 0;
    const kitResetters = new WeakMap();
    let showTimer = 0;
    let releaseTimer = 0;
    let active = null;
    let pending = null;
    let holdGesture = null;
    let lastHeldRoot = null;
    let lastGated = null;
    let pointer = { x: 0, y: 0 };
    let lastDown = null;
    let dismissedTapEl = null;
    let describedEl = null;
    let observer = null;
    let revalidateQueued = false;

    const resetKitHold = root => {
      if (!root) return;
      const fns = kitResetters.get(root);
      if (!fns) return;
      const dummy = { pointerType: 'touch', target: { closest: () => null } };
      for (const fn of fns) fn(dummy);
    };

    const setDescribedBy = (el, text) => {
      const want = Boolean(el && el.isConnected && text && foldTip(el.getAttribute('aria-label')) !== foldTip(text));
      if (describedEl && (describedEl !== el || !want)) {
        const kept = (describedEl.getAttribute('aria-describedby') || '').trim().split(/\s+/).filter(id => id && id !== tipEl.id);
        if (kept.length) describedEl.setAttribute('aria-describedby', kept.join(' '));
        else describedEl.removeAttribute('aria-describedby');
        describedEl = null;
      }
      if (!want) return;
      const ids = (el.getAttribute('aria-describedby') || '').trim().split(/\s+/).filter(Boolean);
      if (!ids.includes(tipEl.id)) {
        ids.push(tipEl.id);
        el.setAttribute('aria-describedby', ids.join(' '));
        describedEl = el;
      }
    };

    const disconnectObserver = () => {
      if (observer) observer.disconnect();
    };
    const queueRevalidate = () => {
      if (revalidateQueued) return;
      revalidateQueued = true;
      queueMicrotask(() => {
        revalidateQueued = false;
        revalidate();
      });
    };
    const syncObservers = () => {
      disconnectObserver();
      if (typeof MutationObserver !== 'function') return;
      const anchors = new Set();
      if (active?.el) anchors.add(active.el);
      if (pending?.el) anchors.add(pending.el);
      if (holdGesture?.el) anchors.add(holdGesture.el);
      if (!anchors.size) return;
      if (!observer) observer = new MutationObserver(queueRevalidate);
      const ancestors = new Set();
      for (const el of anchors) {
        if (!el.isConnected) { queueRevalidate(); continue; }
        observer.observe(el, {
          attributes: true,
          attributeFilter: ['data-tip', 'aria-label', 'hidden', 'disabled', 'aria-disabled', 'class', 'style', 'inert'],
          childList: true,
          subtree: true,
          characterData: true,
        });
        for (let p = el.parentElement; p; p = p.parentElement) {
          ancestors.add(p);
          if (p === document.body) break;
        }
      }
      for (const anc of ancestors) {
        if (anchors.has(anc)) continue;
        observer.observe(anc, {
          childList: true,
          attributes: true,
          attributeFilter: ['hidden', 'inert', 'class', 'style'],
        });
      }
    };

    const cancelPendingHold = () => {
      if (!holdGesture) return;
      const prev = holdGesture;
      holdGesture = null;
      if (!prev.held) resetKitHold(prev.root);
      syncObservers();
    };
    const clearPending = () => {
      clearTimeout(showTimer);
      showTimer = 0;
      pending = null;
      syncObservers();
    };
    const resetTipStyle = () => {
      tipEl.style.width = '';
      tipEl.style.maxWidth = '';
      tipEl.style.maxHeight = '';
      tipEl.style.overflowY = '';
      tipEl.style.transform = '';
      tipEl.style.transformOrigin = '';
      tipEl.style.pointerEvents = '';
    };
    const hideTip = () => {
      clearPending();
      cancelPendingHold();
      clearTimeout(releaseTimer);
      releaseTimer = 0;
      active = null;
      dismissedTapEl = null;
      setDescribedBy(null, '');
      tipEl.hidden = true;
      tipEl.textContent = '';
      resetTipStyle();
      syncObservers();
    };
    const clearMode = mode => {
      if (pending?.mode === mode) clearPending();
      if (active?.mode === mode) hideTip();
    };

    const placeTip = (el, mode) => {
      const { x: vx, y: vy, w: vw, h: vh, scale } = viewport();
      const pad = Math.min(4, Math.floor(Math.min(vw, vh) / 4));
      const maxW = Math.max(0, vw - pad * 2);
      const maxH = Math.max(0, vh - pad * 2);
      resetTipStyle();
      tipEl.style.overflowWrap = 'anywhere';
      tipEl.style.left = '0px';
      tipEl.style.top = '0px';
      const measureAt = s => {
        const effW = maxW > 0 ? Math.floor(maxW / s) : 0;
        tipEl.style.width = '';
        tipEl.style.maxWidth = effW > 0 ? `min(24rem, ${effW}px)` : '';
        tipEl.style.maxHeight = '';
        tipEl.style.overflowY = '';
        tipEl.style.transformOrigin = s < 1 ? '0 0' : '';
        tipEl.style.transform = s < 1 ? `scale(${+s.toFixed(4)})` : '';
        return tipEl.getBoundingClientRect();
      };
      let tipScale = 1;
      let size = measureAt(1);
      if (maxW > 0 && maxH > 0 && (size.width > maxW + 0.5 || size.height > maxH + 0.5)) {
        const minScale = Math.min(1, 1 / scale);
        if (minScale < 1) {
          let lo = minScale;
          let hi = 1;
          let best = minScale;
          for (let i = 0; i < 7; i++) {
            const mid = (lo + hi) / 2;
            const r = measureAt(mid);
            if (r.width <= maxW + 0.25 && r.height <= maxH + 0.25) {
              best = mid;
              lo = mid;
            } else {
              hi = mid;
            }
          }
          tipScale = best;
          size = measureAt(tipScale);
        }
        if (size.height > maxH + 0.5) {
          tipEl.style.maxHeight = `${Math.max(1, Math.floor(maxH / tipScale))}px`;
          tipEl.style.overflowY = 'auto';
          size = tipEl.getBoundingClientRect();
          if (tipEl.scrollHeight > tipEl.clientHeight + 1) {
            tipEl.style.pointerEvents = 'auto';
          }
        }
      }
      if (tipScale < 1 && size.width > 0) {
        const preW = Math.min(Math.floor(maxW / tipScale), Math.ceil(size.width / tipScale));
        if (preW > 0) {
          tipEl.style.width = `${preW}px`;
          size = tipEl.getBoundingClientRect();
        }
      }
      const minX = vx + pad;
      const maxX = vx + vw - pad;
      const minY = vy + pad;
      const maxY = vy + vh - pad;
      let left, top;
      if (mode === 'hover') {
        left = pointer.x + 12 + size.width <= maxX ? pointer.x + 12 : pointer.x - 12 - size.width;
        top = pointer.y + 12 + size.height <= maxY ? pointer.y + 12 : pointer.y - 12 - size.height;
      } else {
        const box = el.getBoundingClientRect();
        if (mode === 'hold' || mode === 'tap') {
          left = box.left + box.width / 2 - size.width / 2;
          top = box.top - 8 - size.height >= minY ? box.top - 8 - size.height : box.bottom + 8;
        } else {
          left = box.left;
          top = box.bottom + 6 + size.height <= maxY || box.top - 6 - size.height < minY
            ? box.bottom + 6
            : box.top - 6 - size.height;
        }
      }
      left = Math.max(minX, Math.min(Math.max(minX, maxX - size.width), left));
      top = Math.max(minY, Math.min(Math.max(minY, maxY - size.height), top));
      tipEl.style.left = `${+left.toFixed(2)}px`;
      tipEl.style.top = `${+top.toFixed(2)}px`;
    };
    const showTip = (el, mode) => {
      const text = resolveTip(el);
      if (!text) { hideTip(); return; }
      clearPending();
      clearTimeout(releaseTimer);
      releaseTimer = 0;
      active = { el, mode, text };
      tipEl.textContent = text;
      tipEl.hidden = false;
      setDescribedBy(el, text);
      placeTip(el, mode);
      syncObservers();
    };
    const scheduleTip = (el, mode, guard) => {
      if (active?.mode === mode && active.el === el) return;
      if (pending?.mode === mode && pending.el === el) return;
      if (active && active.el !== el) hideTip();
      clearPending();
      pending = { el, mode, guard };
      syncObservers();
      showTimer = setTimeout(() => {
        if (pending?.el !== el || pending.mode !== mode || (guard && !guard())) return;
        showTip(el, mode);
      }, TIP_DELAY_MS);
    };

    const revalidate = () => {
      if (pending) {
        const ok = Boolean(resolveTip(pending.el)) && (!pending.guard || pending.guard());
        if (!ok) clearPending();
      }
      if (holdGesture) {
        if (!resolveTip(holdGesture.el)) {
          if (active?.mode === 'hold' && active.el === holdGesture.el) hideTip();
          else cancelPendingHold();
        }
      }
      if (active) {
        const focusOk = active.mode !== 'focus' || document.activeElement === active.el || active.el.contains(document.activeElement);
        const nextText = focusOk ? resolveTip(active.el) : '';
        if (!nextText) {
          hideTip();
          return;
        }
        if (nextText !== active.text) {
          active.text = nextText;
          tipEl.textContent = nextText;
        }
        setDescribedBy(active.el, nextText);
        placeTip(active.el, active.mode);
      }
      syncObservers();
    };

    const gateKitPointerDown = (root, e) => {
      if (!e || (e.pointerType !== 'touch' && e.pointerType !== 'pen')) return null;
      if (lastGated && lastGated.event === e) return lastGated.replacement;
      const btn = e.target?.closest?.('[data-tip], .to-ic');
      const isHoldControl = Boolean(btn && btn.matches('button, a, [role="button"]'));
      let replacement = null;
      if (isHoldControl) {
        const disabled = Boolean(btn.disabled || btn.getAttribute('aria-disabled') === 'true');
        const eligible = e.isPrimary !== false && !disabled && Boolean(resolveTip(btn));
        if (eligible) {
          holdGesture = {
            root,
            el: btn,
            pointerId: e.pointerId,
            pointerType: e.pointerType,
            startX: e.clientX || 0,
            startY: e.clientY || 0,
            held: false,
          };
          lastHeldRoot = root;
          syncObservers();
        } else {
          cancelPendingHold();
          replacement = { pointerType: e.pointerType, target: { closest: () => null } };
        }
      }
      lastGated = { event: e, replacement };
      return replacement;
    };

    const beginKitHoldGate = (root, signal) => {
      const hasOwn = Object.prototype.hasOwnProperty.call(root, 'addEventListener');
      const prev = root.addEventListener;
      const resetters = [];
      kitResetters.set(root, resetters);
      root.addEventListener = function (type, listener, options) {
        const capture = typeof options === 'boolean' ? options : Boolean(options && options.capture);
        const scoped = typeof options === 'boolean' ? { capture, signal } : { ...options, signal };
        if (typeof listener === 'function' && !capture && type === 'pointerdown') {
          resetters.push(ev => listener.call(root, ev));
          const wrapped = function (e) {
            const gated = gateKitPointerDown(root, e);
            return listener.call(this, gated || e);
          };
          return prev.call(this, type, wrapped, scoped);
        }
        return prev.call(this, type, listener, scoped);
      };
      return () => {
        if (hasOwn) root.addEventListener = prev;
        else delete root.addEventListener;
      };
    };

    // Document-level dismissal and pointer lifecycle, bound once across all booted roots.
    document.addEventListener('pointerdown', e => {
      if (e.target === tipEl || tipEl.contains(e.target)) return;
      const scope = e.target?.closest?.('[data-page-root]') || document.body;
      const target = findTipTarget(e.target, scope);
      const wasSameTap = Boolean(active?.mode === 'tap' && target && active.el === target);
      lastDown = { el: target, at: performance.now() };
      hideTip();
      dismissedTapEl = wasSameTap ? target : null;
      if (e.pointerType !== 'touch' && e.pointerType !== 'pen' && lastHeldRoot) {
        resetKitHold(lastHeldRoot);
        lastHeldRoot = null;
      }
    }, { capture: true, signal });
    document.addEventListener('pointermove', e => {
      if (!holdGesture || holdGesture.held || e.pointerId !== holdGesture.pointerId) return;
      if (Math.hypot((e.clientX || 0) - holdGesture.startX, (e.clientY || 0) - holdGesture.startY) >= 8) {
        cancelPendingHold();
      }
    }, { capture: true, signal });
    for (const ev of ['pointerup', 'pointercancel']) {
      document.addEventListener(ev, e => {
        const scope = e.target?.closest?.('[data-page-root]') || document.body;
        const upEl = findTipTarget(e.target, scope);
        if (upEl) lastDown = { el: upEl, at: performance.now() };
        const matched = Boolean(holdGesture && e.pointerId === holdGesture.pointerId);
        if (ev === 'pointercancel' && (!holdGesture || matched) && lastHeldRoot) {
          resetKitHold(lastHeldRoot);
          lastHeldRoot = null;
        }
        if (!matched) return;
        const prev = holdGesture;
        holdGesture = null;
        if (!prev.held) {
          resetKitHold(prev.root);
          if (lastHeldRoot === prev.root) lastHeldRoot = null;
        } else if (active?.mode === 'hold' && active.el === prev.el && !releaseTimer) {
          releaseTimer = setTimeout(() => { if (active?.mode === 'hold') hideTip(); }, TIP_RELEASE_MS);
        }
        syncObservers();
      }, { signal });
    }
    document.addEventListener('keydown', e => {
      const wasHolding = Boolean(holdGesture);
      lastDown = null;
      if (e.key === 'Escape') hideTip();
      if (!wasHolding && lastHeldRoot) {
        resetKitHold(lastHeldRoot);
        lastHeldRoot = null;
      }
    }, { capture: true, signal });
    document.documentElement.addEventListener('pointerleave', () => clearMode('hover'), { signal });
    window.addEventListener('scroll', e => { if (e.target !== tipEl) hideTip(); }, { capture: true, signal });
    for (const ev of ['resize', 'blur', 'pagehide', 'popstate', 'hashchange']) window.addEventListener(ev, hideTip, { signal });
    window.visualViewport?.addEventListener('resize', hideTip, { signal });
    window.visualViewport?.addEventListener('scroll', hideTip, { signal });
    document.addEventListener('visibilitychange', () => { if (document.hidden) hideTip(); }, { signal });

    const retainRoot = (root, signal) => {
      rootCount++;
      signal.addEventListener('abort', () => {
        if (root.contains(active?.el)) hideTip();
        if (root.contains(pending?.el)) clearPending();
        if (holdGesture?.root === root) cancelPendingHold();
        resetKitHold(root);
        kitResetters.delete(root);
        if (lastHeldRoot === root) lastHeldRoot = null;
        if (root.contains(lastDown?.el)) lastDown = null;
        if (root.contains(dismissedTapEl)) dismissedTapEl = null;
        if (root.contains(lastGated?.event.target)) lastGated = null;
        if (--rootCount === 0) {
          controller.abort();
          if (!existingTip) tipEl.remove();
          tipRuntime = null;
        }
      }, { once: true });
    };

    const attachRoot = (root, signal) => {
      root.addEventListener('pointerover', e => {
        if (e.pointerType === 'touch') return;
        const el = findTipTarget(e.target, root);
        if (!el) { clearMode('hover'); return; }
        pointer = { x: e.clientX, y: e.clientY };
        scheduleTip(el, 'hover');
      }, { signal });
      root.addEventListener('pointermove', e => {
        if (e.pointerType === 'touch') return;
        if (pending?.mode === 'hover') pointer = { x: e.clientX, y: e.clientY };
      }, { signal });
      root.addEventListener('pointerleave', () => clearMode('hover'), { signal });

      root.addEventListener('focusin', e => {
        const el = findTipTarget(e.target, root);
        if (!el) { clearMode('focus'); return; }
        if (holdGesture?.el === el || (active?.mode === 'hold' && active.el === el)) return;
        if (lastDown && lastDown.el === el && performance.now() - lastDown.at < 250) return;
        scheduleTip(el, 'focus', () => document.activeElement === el || el.contains(document.activeElement));
      }, { signal });
      root.addEventListener('focusout', () => clearMode('focus'), { signal });

      // D94 chart tap-to-read: explicitly gated to opted-in shipped chart bars; preserves unrelated tooltip behavior.
      root.addEventListener('click', e => {
        if (e.pointerType !== 'touch' && e.pointerType !== 'pen') return;
        const el = findTipTarget(e.target, root);
        if (!el || !isChartTapTarget(el)) return;
        if (dismissedTapEl === el) {
          dismissedTapEl = null;
          return;
        }
        dismissedTapEl = null;
        showTip(el, 'tap');
      }, { signal });

      // I5 touch/pen hold protocol from the kit (v3.2.6 & v3.2.6.1): fenced to the current eligible gesture.
      root.addEventListener('tip-hold', e => {
        if (!holdGesture || holdGesture.root !== root || holdGesture.el !== e.target) return;
        if (!resolveTip(e.target)) { cancelPendingHold(); return; }
        holdGesture.held = true;
        showTip(e.target, 'hold');
      }, { signal });
      root.addEventListener('tip-release', e => {
        if (!holdGesture || !holdGesture.held || holdGesture.root !== root || holdGesture.el !== e.target) return;
        lastDown = { el: e.target, at: performance.now() };
        holdGesture = null;
        if (active?.mode !== 'hold' || active.el !== e.target) { syncObservers(); return; }
        clearTimeout(releaseTimer);
        releaseTimer = setTimeout(() => { if (active?.mode === 'hold') hideTip(); }, TIP_RELEASE_MS);
        syncObservers();
      }, { signal });
    };

    return { retainRoot, beginKitHoldGate, attachRoot };
  };
  const getTipRuntime = () => (tipRuntime ||= createTipRuntime());
  const tooltipOn = (root, signal) => getTipRuntime().attachRoot(root, signal);

  // Page modules register with mount(name, render) before DOMContentLoaded. Each matching placeholder is passed to
  // render(element) once. Return a promise if the initial draw is asynchronous. Use nodes() for carried helper markup.
  // The exported method is the only place carried markup becomes DOM nodes.
  const refreshControl = scope => {
    const page = pageFor(scope);
    return page ? pageControlApi.get(page)?.refresh?.() : undefined;
  };
  const refreshInbox = (scope, { enable = false } = {}) => {
    const page = pageFor(scope);
    if (!page) return undefined;
    if (enable) pageBoardEnabled.add(page);
    return pageBoardRefresh.get(page)?.();
  };
  const releaseControl = scope => {
    const page = pageFor(scope);
    if (!page) return;
    pageControlApi.get(page)?.setActive(false);
    pageControlApi.delete(page);
    pageControl.delete(page);
    pageBoardEnabled.delete(page);
    pageBoardRefresh.delete(page);
  };
  const { nodes } = window.CESite = Object.freeze({
    nodes(markup) {
      const holder = document.createElement('template');
      holder.innerHTML = markup;
      return holder.content;
    },
    boot, dispose, setActive, mount, drawBar, setStatus, setStopped,
    refreshControl, refreshInbox, releaseControl, barArgs, pickerArgs, calArgs,
    setMoreExtras, buildMoreLinks, closeMoreMenu, patchWorkTabsInPlace,
  });
  C.useSink(nodes);

  // ---- boot: bind a page root until its owner disposes it ----
  const booted = new WeakMap();
  const earlyBars = new WeakMap();
  const rootFor = scope => (scope?.matches?.('[data-page-root]') ? scope : scope?.closest?.('[data-page-root]')) || null;
  function releaseEarlyBar(root) {
    const early = root && earlyBars.get(root);
    if (!early) return;
    earlyBars.delete(root);
    early.abort();
  }
  function mountEarlyBar(root) {
    if (!root || booted.has(root) || earlyBars.has(root)) return;
    const page = root.querySelector(':scope > .page');
    if (!page || page.querySelector('[data-om-bar="off"]')) return;
    const early = new AbortController();
    earlyBars.set(root, early);
    root.toggleAttribute('data-touch', typeof matchMedia === 'function' && matchMedia('(pointer: coarse)').matches);
    const initialBarState = { working: null, inbox: { cards: [], posts: [], coverage: 'unavailable' } };
    drawBar(page, initialBarState, early.signal);
    if (!page.querySelector('[data-om-bar-owner]') && page.dataset.cePlace) placeMenu(page, early.signal);
  }
  function dispose(root) {
    const target = rootFor(root);
    releaseEarlyBar(target);
    const boot = target && booted.get(target);
    if (!boot) return;
    booted.delete(target);
    boot.lifetime.abort();
  }

  function setActive(root, enabled) {
    const target = rootFor(root);
    const boot = target && booted.get(target);
    if (!boot) return;
    boot.setActive(Boolean(enabled));
  }

  function boot(root, options = {}) {
    if (!root) return;
    releaseEarlyBar(root);
    if (booted.has(root)) return booted.get(root).ready;
    const lifetime = new AbortController();
    const entry = { lifetime, setActive() {} };
    booted.set(root, entry);
    try {
      const started = start(root, lifetime.signal, options);
      entry.setActive = started.setActive;
      entry.ready = started.ready.catch(error => {
        if (booted.get(root) === entry) dispose(root);
        throw error;
      });
    } catch (error) {
      dispose(root);
      throw error;
    }
    return entry.ready;
  }

  function start(root, signal, options = {}) {
    const startActive = options?.active !== false;
    const page = root.querySelector(':scope > .page');
    const coarse = typeof matchMedia === 'function' ? matchMedia('(pointer: coarse)') : null;
    const touch = () => {
      root.toggleAttribute('data-touch', Boolean(coarse?.matches));
      C.hitCells(root);
    };
    touch();
    if (coarse) {
      coarse.addEventListener('change', touch);
      signal.addEventListener('abort', () => coarse.removeEventListener('change', touch), { once: true });
    }
    const tips = getTipRuntime();
    tips.retainRoot(root, signal);
    const endKitGate = tips.beginKitHoldGate(root, signal);
    const existingKitObserver = root._utbMut;
    try {
      C.kitOn(root);
    } finally {
      endKitGate();
      // The carried kit stores its observer on the root and installs its listeners synchronously.
      if (!existingKitObserver && root._utbMut) {
        signal.addEventListener('abort', () => {
          root._utbMut.disconnect();
          delete root._utbMut;
        }, { once: true });
      }
    }
    datePickerOn(root, signal);
    tooltipOn(root, signal);
    const markReady = () => {
      if (signal.aborted) return;
      touch();
      document.documentElement.dataset.ready = '1';
    };
    const pageOwnsBar = Boolean(page.querySelector('[data-om-bar-owner]'));
    const barOff = Boolean(page.querySelector('[data-om-bar="off"]'));
    const systemBar = Boolean(page.querySelector('[data-om-mount^="system-"]'));
    const pageOwnsControl = Boolean(page.querySelector('[data-om-mount="browser"], [data-om-mount="phone"]'));
    const tabMount = page.querySelector(Object.keys(workTabMounts).map(name => `[data-om-mount="${name}"]`).join(','));
    const tabKey = tabMount && workTabMounts[tabMount.dataset.ceMount];
    const emptyInbox = { cards: [], posts: [], coverage: 'unavailable' };
    const initialBarState = { working: null, inbox: emptyInbox };
    if (!barOff) {
      drawBar(page, initialBarState, signal);
      bindMoreMenu(page, signal);
    }
    if (tabKey) patchWorkTabsInPlace(page, tabKey, {}, tabMount);
    const controlApi = (pageOwnsControl || barOff) ? null : bindControl(page, signal, { active: startActive });
    if (controlApi) {
      pageControlApi.set(page, controlApi);
      signal.addEventListener('abort', () => {
        if (pageControlApi.get(page) === controlApi) pageControlApi.delete(page);
      }, { once: true });
    }
    if (!pageOwnsBar && !barOff && page.dataset.cePlace) placeMenu(page, signal);
    const inboxReady = !barOff && (!pageOwnsBar || systemBar) ? bindSharedInbox(page, signal) : null;
    let boardRequest = null;
    let boardFailed = false;
    let requestedActive = startActive;
    let suspended = !startActive;
    const abortBoard = () => {
      boardRequest?.abort();
      boardRequest = null;
    };
    signal.addEventListener('abort', abortBoard, { once: true });
    const refreshBoard = async () => {
      if (boardRequest || (pageOwnsBar && !systemBar && !pageBoardEnabled.has(page))) return;
      const read = new AbortController();
      boardRequest = read;
      const previous = lastBar.get(page);
      drawBar(page, { ...previous, live: 'busy', status: boardFailed ? 'Reconnecting…' : 'Updating…' });
      const tabsReady = tabKey && readWorkTabs(read.signal).catch(() => ({})).then(tabs => {
        if (!read.signal.aborted) patchWorkTabsInPlace(page, tabKey, tabs, tabMount);
      });
      try {
        const data = await readBar(read.signal);
        if (read.signal.aborted) return;
        drawBar(page, { ...data, at: new Date() });
        boardFailed = false;
      } catch {
        if (read.signal.aborted) return;
        drawBar(page, { working: null, inbox: emptyInbox, live: 'stale', status: 'Stale read' });
        boardFailed = true;
      } finally {
        await tabsReady;
        if (boardRequest === read) boardRequest = null;
      }
    };
    if (!barOff && (!pageOwnsBar || systemBar)) {
      pageBoardRefresh.set(page, refreshBoard);
      signal.addEventListener('abort', () => {
        if (pageBoardRefresh.get(page) === refreshBoard) pageBoardRefresh.delete(page);
      }, { once: true });
    }
    const liveBar = Boolean(csrf && !barOff);
    const refresh = () => {
      if (!signal.aborted && !suspended && root.isConnected) {
        return Promise.all([refreshBoard(), controlApi?.refresh()]);
      }
    };
    if (liveBar && page.querySelector('[data-om-mount="files"]')) {
      window.addEventListener('om-evidence-post-read', () => {
        if (suspended || !root.isConnected) return;
        abortBoard();
        refreshBoard();
      }, { signal });
    }
    const suspendRoot = () => {
      if (suspended) return;
      suspended = true;
      abortBoard();
      if (tabKey) patchWorkTabsInPlace(page, tabKey, {}, tabMount);
      controlApi?.setActive(false);
    };
    const activateRoot = () => {
      if (!suspended) return;
      suspended = false;
      touch();
      controlApi?.setActive(true);
      if (liveBar) refresh();
    };
    const setRootActive = enabled => {
      if (signal.aborted) return;
      const next = Boolean(enabled);
      requestedActive = next;
      if (!next) {
        suspendRoot();
        return;
      }
      activateRoot();
    };
    window.addEventListener('pagehide', event => {
      pageStopped.delete(page);
      if (event.persisted) {
        suspendRoot();
      } else {
        requestedActive = false;
        suspended = true;
        dispose(root);
      }
    }, { signal });
    window.addEventListener('pageshow', event => {
      if (!event.persisted || signal.aborted) return;
      if (requestedActive && root.isConnected) {
        activateRoot();
      }
    }, { signal });
    const barReady = liveBar && startActive ? document.fonts.ready.then(refresh) : document.fonts.ready;
    const ready = Promise.all([mount(root), barReady, inboxReady]).then(markReady);
    if (liveBar) {
      if (!pageOwnsBar) {
        const interval = setInterval(() => { if (root.isConnected && !document.hidden && !suspended) refresh(); }, 30000);
        signal.addEventListener('abort', () => clearInterval(interval), { once: true });
      }
      document.addEventListener('visibilitychange', () => {
        if (!document.hidden && root.isConnected && !suspended) refresh();
      }, { signal });
      if (tabKey === 'system') {
        tabMount.addEventListener('click', event => {
          if (event.target.closest('[data-sys-refresh]')) refreshBoard();
        }, { signal });
      }
    }
    return { ready, setActive: setRootActive };
  }
  const initialRoot = document.querySelector('[data-page-root]');
  if (document.readyState === 'interactive' || document.readyState === 'complete') {
    boot(initialRoot);
  } else {
    if (document.readyState === 'loading') mountEarlyBar(initialRoot);
    document.addEventListener('DOMContentLoaded', () => boot(document.querySelector('[data-page-root]')), { once: true });
  }
})();
