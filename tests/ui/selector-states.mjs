// Real helper calls, Agent Map engine instances, and runtime state drivers
// for R5 / PoD#3b selector reachability coverage (v3.2.3).
// Pure browser/isomorphic ESM: no Node built-ins, no external evidence paths.

export const TINY_GIF = 'data:image/gif;base64,R0lGODlhAQABAAAAACw=';

export function makeSyntheticFleet({
  directorExtras = {},
  extraAnalysts = [],
  workerFallback = false,
  includeExtraLanes = false,
} = {}) {
  const leads = [
    {
      id: 'lead-a',
      role: 'lead',
      title: 'os',
      ln: 0,
      st: 'working',
      since: '16:00',
      model: 'Opus 4.6',
      effort: 'med',
      prov: 'claude',
      kids: [
        {
          id: 'coord-a',
          role: 'coordinator',
          issue: '#794',
          title: 'Carry v3.2.1',
          ln: 0,
          st: 'working',
          since: '16:10',
          model: 'Sol 5.4',
          effort: 'med',
          prov: 'codex',
          kids: [
            {
              id: 'b-a1',
              role: 'builder',
              title: 'Selector guard',
              ln: 0,
              st: 'working',
              since: '16:12',
              model: 'Neon 4',
              effort: 'high',
              prov: 'antigravity',
              ...(workerFallback
                ? { fb: { reason: 'quota' }, req: { model: 'Opus 4.6', effort: 'high' } }
                : {}),
            },
            {
              id: 'r-a1',
              role: 'reviewer',
              title: 'Review C3',
              ln: 0,
              st: 'review',
              since: '16:14',
              model: 'Sol 5.4',
              effort: 'high',
              prov: 'codex',
            },
          ],
        },
      ],
    },
    {
      id: 'lead-b',
      role: 'lead',
      title: 'pod',
      ln: 1,
      st: 'working',
      since: '15:50',
      model: 'Opus 4.6',
      effort: 'med',
      prov: 'claude',
      health: 'absent',
      kids: [
        {
          id: 'b-b1',
          role: 'builder',
          title: 'Pod runner',
          ln: 1,
          st: 'working',
          since: '16:05',
          model: 'Neon 4',
          effort: 'med',
          prov: 'antigravity',
          silent: 14,
          lastOut: '16:04',
        },
        {
          id: 'b-b2',
          role: 'builder',
          title: 'Waiting task',
          ln: 1,
          st: 'you',
          since: '16:02',
          model: 'Sol 5.4',
          effort: 'med',
          prov: 'codex',
        },
        {
          id: 'b-b3',
          role: 'builder',
          title: 'Failed task',
          ln: 1,
          st: 'failed',
          since: '16:01',
          model: 'Sol 5.4',
          effort: 'med',
          prov: 'codex',
        },
        {
          id: 'b-b4',
          role: 'builder',
          title: 'Finished task',
          ln: 1,
          st: 'finished',
          since: '15:55',
          model: 'Neon 4',
          effort: 'low',
          prov: 'antigravity',
        },
        {
          id: 'b-b5',
          role: 'builder',
          title: 'Queued task',
          ln: 1,
          st: 'queued',
          since: '16:17',
          model: 'Neon 4',
          effort: 'low',
          prov: 'antigravity',
        },
        {
          id: 'b-b6',
          role: 'builder',
          title: 'Idle task',
          ln: 1,
          st: 'idle',
          since: '15:40',
          model: 'Neon 4',
          effort: 'low',
          prov: 'antigravity',
        },
      ],
    },
    {
      id: 'lead-c',
      role: 'lead',
      title: 'project.example.com',
      ln: 2,
      st: 'idle',
      since: '14:00',
      model: 'Sonnet 4.6',
      effort: 'med',
      prov: 'claude',
      kids: [],
    },
    {
      id: 'lead-d',
      role: 'lead',
      title: 'demo-app',
      ln: 3,
      st: 'idle',
      since: '14:10',
      model: 'Sonnet 4.6',
      effort: 'med',
      prov: 'claude',
      kids: [],
    },
  ];
  if (includeExtraLanes) {
    leads.push(
      {
        id: 'lead-e',
        role: 'lead',
        title: 'demo-client',
        ln: 4,
        st: 'idle',
        since: '14:20',
        model: 'Sonnet 4.6',
        effort: 'med',
        prov: 'claude',
        kids: [],
      },
      {
        id: 'lead-f',
        role: 'lead',
        title: 'theme',
        ln: 5,
        st: 'idle',
        since: '14:30',
        model: 'Sonnet 4.6',
        effort: 'med',
        prov: 'claude',
        kids: [],
      },
    );
  }
  return {
    director: {
      id: 'director',
      role: 'director',
      title: 'Director',
      st: 'working',
      since: '08:30',
      model: 'Opus 4.6',
      effort: 'med',
      prov: 'claude',
      ...directorExtras,
    },
    analysts: [
      {
        id: 'an-1',
        role: 'analyst',
        title: 'dev-renovation',
        st: 'working',
        since: '15:00',
        model: 'Opus 4.6',
        effort: 'high',
        prov: 'claude',
        kids: [
          {
            id: 'des-1',
            role: 'designer',
            title: 'Designer',
            st: 'finished',
            since: '15:24',
            model: 'Opus 4.6',
            effort: 'high',
            prov: 'claude',
          },
        ],
      },
      ...extraAnalysts,
    ],
    scouts: [
      {
        id: 'sc-1',
        role: 'scout',
        title: 'Browser scout',
        st: 'working',
        since: '16:15',
        model: 'Neon 4',
        effort: 'low',
        prov: 'antigravity',
      },
    ],
    leads,
  };
}

function makeLogRow(C, time, who, kind, msg, extraCls = '') {
  return `<div class="am-log-row${extraCls ? ' ' + extraCls : ''}"><span class="lt">${C.esc(time)}</span><b>${C.esc(who)}</b><span class="lk k-${C.esc(kind)}">${C.esc(kind)}</span><span class="lm">${C.esc(msg)}</span></div>`;
}

function addStateBlock(container, stateId, html, { width = 1200, touch = false } = {}) {
  const sec = container.ownerDocument.createElement('section');
  sec.dataset.keptState = stateId;
  const vp = container.ownerDocument.createElement('div');
  vp.className = 'vp';
  vp.dataset.w = String(width);
  if (touch) vp.setAttribute('data-touch', '');
  vp.style.width = `${width}px`;
  vp.innerHTML = html;
  sec.append(vp);
  container.append(sec);
  return { sec, vp };
}

function mountMapInState(container, stateId, {
  data,
  cfg = {},
  width = 1200,
  touch = false,
  inView = false,
} = {}) {
  const { sec, vp } = addStateBlock(
    container,
    stateId,
    '<div class="page"><div class="am-split no-drw" data-am-split><div class="am-main"><div class="am3" data-identity="agent-map"></div></div></div></div>',
    { width, touch },
  );
  const el = vp.querySelector('.am3');
  if (inView) el.classList.add('in-view');
  const A = window.CEAM;
  const am = new A.AgentMap(el, {
    data,
    hb: 760,
    H: 0,
    chrome: 88,
    touch,
    live: false,
    ...cfg,
  });
  return { sec, vp, el, am };
}

/**
 * Mounts every kept selector from REPORT-v3.2.1.md (plus the 2 real :disabled
 * checkbox selectors) inside #kept-states using real CEUI helpers, real CEAM
 * AgentMap instances/methods, the checker form, and real runtime DOM states.
 */
export async function mountKeptStates(container, { C = window.CEUI, A = window.CEAM, doc = document } = {}) {
  container.innerHTML = '';
  A.amMeasure();

  // 1. Helper argument values (49 unique / 51 CSS instances)
  // These names hash to lanes 4 and 5. The main gallery covers only lanes 0 through 3.
  addStateBlock(
    container,
    'repo-lanes-4-5',
    `<div class="kit-row">${C.repo('ui-f')}${C.repo('ui-a')}</div>`,
  );

  addStateBlock(
    container,
    'badge-tones',
    `<div class="kit-row">${C.badge('info', 'not merged')}${C.badge('working', 'working')}</div>`,
  );

  addStateBlock(
    container,
    'wbtabs-hi-steps',
    C.wbTabs('work', { steps: 3, hiSteps: true, agents: 8 }),
  );

  addStateBlock(
    container,
    'topbar-fill-you',
    C.topBar({
      active: 'work',
      subject: 'work',
      glyph: 'warn',
      fill: 'you',
      short: '2 need you',
      long: '2 waiting on j3w1',
      status: 'updated 16:18',
      tone: 'warn',
    }),
  );

  addStateBlock(
    container,
    'barchart-s3-s4',
    C.barChart({
      id: 'kept-chart-s3-s4',
      caption: 'Four chart series',
      colHead: 'day',
      ticks: [0, 2, 4, 6],
      cols: [
        { label: 'Dec 2', full: 'Dec 2' },
        { label: 'Dec 3', full: 'Dec 3', today: true },
      ],
      series: [
        { name: 'S1', cls: 's1' },
        { name: 'S2', cls: 's2' },
        { name: 'S3', cls: 's3' },
        { name: 'S4', cls: 's4' },
      ],
      rows: [[1, 2], [1, 1], [1, 1], [1, 1]],
    }),
  );

  addStateBlock(
    container,
    'stackbar-tones-series',
    C.stackBar({
      label: 'Kept stack bar',
      parts: [
        { name: 'danger', n: 1, tone: 'danger' },
        { name: 'warn', n: 1, tone: 'warn' },
        { name: 'info', n: 1, tone: 'info' },
        { name: 's3', n: 1, series: 's3' },
        { name: 's4', n: 1, series: 's4' },
        { name: 'other', n: 1 },
      ],
    }),
  );

  addStateBlock(
    container,
    'lrow-disabled-money',
    C.listRows('Kept disabled row', [
      {
        href: '/steps/794',
        title: 'Disabled archived row',
        meta: ['Already closed'],
        end: C.raw(C.money(128.5, { dir: 'in' })),
        disabled: true,
      },
    ]),
  );

  addStateBlock(
    container,
    'thumb-variants',
    `<div class="kit-row">${
      C.thumb({ src: TINY_GIF, alt: 'Portrait 3x4', ratio: '3x4' })
      + C.thumb({ src: TINY_GIF, alt: 'Wide 16x9', ratio: '16x9' })
      + C.thumb({ src: TINY_GIF, alt: 'Active thumb', state: 'active' })
      + C.thumb({ src: TINY_GIF, alt: 'Missing thumb', state: 'missing' })
    }</div>`,
  );

  addStateBlock(
    container,
    'doc-editor-near',
    C.docEditor({
      id: 'kept-doc-near',
      label: 'Near-limit note',
      value: '123456789',
      max: 10,
      help: 'Maximum 10 chars',
    }),
  );

  addStateBlock(
    container,
    'timeline-tones-actions',
    C.timeline('Kept timeline', [
      {
        tone: 'warn',
        node: C.raw(C.sg('warn')),
        title: 'Needs approval',
        meta: ['16:10'],
        action: { icon: 'more', label: 'Row actions 1' },
      },
      {
        tone: 'danger',
        node: C.raw(C.sg('danger')),
        title: 'Check failed',
        meta: ['16:12'],
        action: { icon: 'more', label: 'Row actions 2' },
      },
      {
        tone: 'info',
        node: C.raw(C.sg('info')),
        title: 'Queued check',
        meta: ['16:15'],
        action: { icon: 'more', label: 'Row actions 3' },
      },
    ]),
  );

  addStateBlock(
    container,
    'am-log-escalation',
    `<section class="panel am-session-log">${makeLogRow(C, '16:18', 'os', 'escalation', 'Blocked on test gate')}</section>`,
  );

  // Agent Map helper-arg states
  mountMapInState(container, 'am-route-marks', {
    data: makeSyntheticFleet({
      directorExtras: { silent: 12, lastOut: '16:06' },
      workerFallback: true,
    }),
    cfg: { detail: 3 },
  });

  mountMapInState(container, 'am-zone-counts', {
    data: makeSyntheticFleet({
      extraAnalysts: [
        {
          id: 'an-rev',
          role: 'analyst',
          title: 'Reviewing analyst',
          st: 'review',
          since: '16:05',
          model: 'Opus 4.6',
          effort: 'high',
          prov: 'claude',
        },
        {
          id: 'an-fail',
          role: 'analyst',
          title: 'Failed analyst',
          st: 'failed',
          since: '16:02',
          model: 'Opus 4.6',
          effort: 'high',
          prov: 'claude',
        },
      ],
    }),
    cfg: { detail: 2 },
    width: 1440,
  });

  {
    const { am } = mountMapInState(container, 'am-signals-fail', {
      data: makeSyntheticFleet(),
      cfg: { detail: 2 },
    });
    am.freeze({ from: 'director', to: 'lead-a', kind: 'FAIL', text: 'FAIL', t: 0.5 });
  }

  {
    const { am } = mountMapInState(container, 'am-signals-escalation', {
      data: makeSyntheticFleet(),
      cfg: { detail: 2 },
    });
    am.freeze({ from: 'director', to: 'lead-a', kind: 'escalation', text: 'escalation', t: 0.5 });
  }

  {
    const { am } = mountMapInState(container, 'am-signals-question', {
      data: makeSyntheticFleet(),
      cfg: { detail: 2 },
    });
    am.freeze({ from: 'director', to: 'lead-a', kind: 'question', text: 'question', t: 0.5 });
  }

  {
    const { am } = mountMapInState(container, 'am-signals-mail-done', {
      data: makeSyntheticFleet(),
      cfg: { detail: 2 },
    });
    am.pill('lead-a', 'mail', 'mail', 0, 'director');
    am.pill('lead-b', 'worker_done', 'worker_done', 0, 'director');
  }

  // 2. Checker-drawn form (1 unique / 1 CSS instance)
  addStateBlock(
    container,
    'checker-empty-direct-icon',
    `<div class="empty">${C.ic('inbox')}<b>Nothing here</b><span>Direct .empty > .ic form checked by C29</span></div>`,
  );

  // 3. Runtime states (21 unique / 23 CSS instances, excluding the 5 view-transition pseudos probed via API)
  addStateBlock(
    container,
    'am-log-new',
    `<section class="panel am-session-log">${makeLogRow(C, '16:18', 'pod', 'dispatch', 'Fresh event arrived', 'is-new')}</section>`,
  );

  mountMapInState(container, 'am-hub-selected', {
    data: makeSyntheticFleet(),
    cfg: { detail: 2, sel: 'director' },
  });

  mountMapInState(container, 'am-hub-unfocused', {
    data: makeSyntheticFleet(),
    cfg: { detail: 2, sel: 'ext-peer' },
  });

  {
    const { am } = mountMapInState(container, 'am-signal-hit', {
      data: makeSyntheticFleet(),
      cfg: { detail: 2 },
    });
    // Self-target lands synchronously via AgentMap.signal -> land() -> adds .is-hit.
    am.signal({ from: 'lead-a', to: 'lead-a', kind: 'dispatch', text: 'dispatch' });
  }

  {
    const { am } = mountMapInState(container, 'am-node-added', {
      data: makeSyntheticFleet(),
      cfg: { detail: 2 },
    });
    am.addAgent('lead-a', {
      id: 'b-added',
      role: 'builder',
      title: 'Runtime added worker',
      ln: 0,
      st: 'working',
      since: '16:18',
      model: 'Neon 4',
      effort: 'high',
      prov: 'antigravity',
    });
  }

  let pillOutObservedViaTimer = false;
  {
    const { am, el } = mountMapInState(container, 'am-pill-out', {
      data: makeSyntheticFleet(),
      cfg: { detail: 2 },
    });
    am.pill('lead-a', 'dispatch', 'fade', 1, 'director');
    await new Promise(resolve => setTimeout(resolve, 25));
    pillOutObservedViaTimer = Boolean(el.querySelector('.am3-pill.is-out'));
    // Also keep a stationary pill in .is-out so later synchronous queries never race the 220ms removal timer.
    am.pill('lead-b', 'dispatch', 'fade-hold', 0, 'director');
    const held = el.querySelector('.am3-pill[data-to="lead-b"]');
    if (held) held.classList.add('is-out');
  }

  {
    const { vp } = addStateBlock(
      container,
      'range2-active-handle',
      C.range2({ id: 'kept-rng2', label: 'Delay', min: 0, max: 60, step: 5, lo: 15, hi: 45, unit: 's' }),
    );
    const root = vp.querySelector('[data-rng2]');
    const lo = root.querySelector('.rng2-lo');
    C.range2Sync(root, lo);
  }

  {
    const { vp } = addStateBlock(
      container,
      'tmap-zoomed',
      '<div class="tmap" data-tmap-root><button type="button" class="tmap-blk" data-tmap-zoom="evidence"><span><b>evidence</b><small>repos</small></span><span class="tz">96 GiB</span></button></div>',
    );
    const root = vp.querySelector('[data-tmap-root]');
    const blk = vp.querySelector('[data-tmap-zoom]');
    root.classList.add('zoomed');
    blk.classList.add('is-zoom');
  }

  // Live Agent Map playback states (:root[data-am-play="on"] + .am3.in-view)
  doc.documentElement.dataset.amPlay = 'on';

  mountMapInState(container, 'am-live-play-chip', {
    data: makeSyntheticFleet(),
    cfg: { detail: 0, touch: false },
    inView: true,
  });

  mountMapInState(container, 'am-live-play-line', {
    data: makeSyntheticFleet(),
    cfg: { detail: 2, touch: false },
    inView: true,
  });

  mountMapInState(container, 'am-live-play-focus-chip', {
    data: makeSyntheticFleet(),
    cfg: { detail: 0, touch: false, sel: 'lead-a' },
    inView: true,
  });

  mountMapInState(container, 'am-live-play-focus-line', {
    data: makeSyntheticFleet(),
    cfg: { detail: 2, touch: false, sel: 'lead-a' },
    inView: true,
  });

  // 4. Real :disabled checkbox state (not stripped by the guard)
  addStateBlock(
    container,
    'cbx-disabled',
    '<label class="cbx"><input type="checkbox" disabled><span>Disabled checkbox</span></label>'
      + '<label class="cbx"><input type="checkbox" checked disabled><span>Checked disabled checkbox</span></label>'
      + '<label class="cbx"><input type="radio" checked disabled><span>Checked disabled radio</span></label>',
  );

  return { pillOutObservedViaTimer };
}

/**
 * Mounts broad real CEUI helper and CEAM AgentMap instances representing
 * approved frame helper usage (separate from #kept-states).
 */
export function mountHelperGallery(container, { C = window.CEUI, A = window.CEAM } = {}) {
  container.innerHTML = '';
  A.amMeasure();

  const sampleInbox = {
    cards: [
      { kind: 'Card', icon: 'steps', plan: 'os', title: '#794 (Carry v3.2.1)', sub: 'R5 guard', age: '5m', href: '/steps/794', note: 'open' },
    ],
    posts: [
      { kind: 'Plan so far', icon: 'file', plan: 'dev-renovation', title: 'v3.2.1 settled', age: '12m', href: '/files/plan' },
    ],
  };

  const renderKit = (prefix, width, touch) => {
    const html = [
      C.topBar({ active: 'work', subject: 'work', short: '8 working', long: 'Agents · 8 working', status: 'updated 16:18', tone: 'ok', menu: 'more', inbox: sampleInbox, uid: prefix + '1' }),
      C.topBar({ stopped: true, fill: 'danger', short: 'Stopped', long: 'Agents stopped', menu: 'inbox', inbox: sampleInbox, uid: prefix + '2' }),
      C.topBar({ active: 'work', subject: 'work', live: 'stale', proved: false, menu: 'inbox', inbox: { cards: [], posts: [] }, uid: prefix + '3' }),
      C.wbTabs('work', { steps: 2, prev: 1, note: 'China time', agents: 8 }),
      C.tabStrip('Screen', [['both', 'Both', 'screen', '']], 'both', '', '200%'),
      C.pwTabs('waits'),
      C.filesTabs('downloads'),
      C.filesTabs('evidence'),
      `<div class="kit-row">${
        C.provIc('claude') + C.provIc('codex') + C.provIc('antigravity')
        + C.ic('work-opt1', 'ic-sm') + C.ic('close', 'ic-xs')
        + C.sg('ok') + C.sg('warn') + C.sg('danger') + C.sg('working') + C.sg('info') + C.sg('review') + C.sg('neutral') + C.sg('queued') + C.sg('loading') + C.sg('unknown')
        + C.sgPlain('absent') + C.sgPlain('unknown') + C.sgPlain('fallback') + C.sgPlain('silent')
        + C.rm('★') + C.rm('◎') + C.rm('⚒') + C.rm('⌕') + C.rm('◇') + C.rm('✎') + C.rm('▤') + C.rm('▦')
        + C.st('ok', 'finished') + C.st('warn', 'waiting') + C.st('danger', 'failed') + C.st('working', 'working') + C.st('review', 'in review') + C.st('neutral', 'idle') + C.st('queued', 'queued') + C.st('info', 'not merged') + C.st('loading', 'loading') + C.st('unknown', 'state not reported')
        + C.badge('ok', 'finished') + C.badge('warn', 'waiting') + C.badge('danger', 'failed') + C.badge('review', 'in review') + C.badge('neutral', 'idle')
        + C.kindInline('send', 'Telegram', 'telegram') + C.kindInline('file', 'Spec')
        + C.gitSym('merge', 'merged') + C.gitSym('unmerged', 'not merged') + C.gitSym('check', 'done', true)
        + C.diff(12, 3) + C.diff(0, 0)
        + C.repo('os') + C.repo('pod') + C.repo('ui-d') + C.repo('ui-e')
        + C.iss('#794 (Carry v3.2.1)')
      }</div>`,
      `<div class="kit-cell">
        <span class="brand-chip" data-identity="github">GitHub</span>
        <div class="kit-do">
          <span class="kd-l ok">Do</span><div class="kd-x tile">${C.badge('ok', 'Ready')}</div>
          <span class="kd-l no">Avoid</span><div class="kd-x tile" data-kit-wrong="badge-long">${C.badge('ok', 'All the tasks are ready')}</div>
        </div>
      </div>`,
      ...[true, false].map(on => `<button type="button" class="sw" role="switch" aria-checked="${on}"${on ? '' : ' aria-disabled="true"'}>
        <span class="t-sw-track" aria-hidden="true"><span class="t-sw-thumb"></span></span>
        <span>Auto</span><span class="t-sw-st">${on ? 'On' : 'Off'}</span></button>`),
      '<div class="am-v11"><div class="dcol"><div class="nd side s-you"><span class="dot s-you"></span>Waiting</div></div></div>',
      C.tSelect({ id: prefix + '-sel-open', label: 'Project', options: [['All', 7], ['pod', 2]], value: 'All', open: true }),
      C.tSelect({ id: prefix + '-sel-closed', label: 'Repo', options: [['All', 7], ['pod', 2]], value: 'pod', open: false }),
      C.datePicker({ id: prefix + '-dp-open', label: 'Date', value: '2026-12-03', open: true }),
      C.datePicker({ id: prefix + '-dp-inv', label: 'Invalid', value: '', typed: 'bad', invalid: 'Use Mon D' }),
      C.datePicker({ id: prefix + '-dp-dis', label: 'Disabled', value: '2026-12-03', disabled: true, help: 'Locked' }),
      C.datePicker({ id: prefix + '-dp-help', label: 'Help', value: '', help: 'Optional date' }),
      C.listRows('Gallery rows', [
        { href: '/steps/1', title: 'Standard row', meta: ['Line one', 'Line two'], end: C.raw(C.st('ok', 'done')), icon: C.raw(C.ic('file', 'ic-sm')), current: true, go: true },
        { title: 'Button two-line row', meta: ['Meta'], ends: [C.raw(C.money(420, { dir: 'in', tint: true })), C.raw(C.money(-85, { dir: 'out', tint: true }))], action: { icon: 'more', label: 'Act' } },
        { title: 'Disabled button row', meta: ['Meta'], end: C.raw(C.money(90, { dir: 'in' })), disabled: true, action: { icon: 'more', label: 'Disabled act' } },
        { title: 'Hover state row', state: 'hover' },
        { title: 'Active state row', state: 'active' },
        { title: 'Focus state row', state: 'focus' },
      ]),
      C.timeline('Gallery timeline', [
        { tone: 'ok', node: C.raw(C.sg('ok')), title: 'Merged', meta: ['16:00'], ends: [C.raw(C.money(100)), C.raw(C.st('ok', 'ok'))] },
        { tone: 'review', node: C.raw(C.sg('review')), title: 'In review', meta: ['16:10'], current: true, ends: [C.raw(C.money(0)), C.raw(C.st('review', 'review'))] },
      ]),
      C.stackBar({ label: 'Gallery stack', parts: [{ name: 'ok', n: 3, tone: 'ok' }, { name: 'review', n: 2, tone: 'review' }, { name: 's1', n: 1, series: 's1' }, { name: 's2', n: 1, series: 's2' }, { name: 'free', n: 1, series: 'free' }, { name: 'zero', n: 0, tone: 'neutral' }] }),
      C.stackBar({ label: 'Empty stack', parts: [] }),
      C.toolbar({
        label: 'Gallery toolbar',
        views: C.raw(
          C.choice({ label: 'View', options: ['All', { v: 'Dis', label: 'Disabled', disabled: true }], value: 'All', state: 'hover' })
          + C.choice({ label: 'Act', options: ['One', 'Two'], value: 'One', state: 'active' })
          + C.choice({ label: 'Foc', options: ['One', 'Two'], value: 'One', state: 'focus' }),
        ),
        filters: C.raw(C.choice({ label: 'Locked', options: ['A', 'B'], value: 'A', disabled: true })),
        actions: C.raw(
          C.btnIc({ icon: 'check', label: 'Approve' })
          + C.btnIc({ icon: 'send', label: 'Send', to: 'agent', cls: 'pri' })
          + C.btnIc({ icon: 'file', label: 'Export' })
          + '<button type="button" class="btn to-ic is-collapsed" aria-label="Collapsed">' + C.ic('file', 'ic-sm') + '<span class="lbl">Collapsed</span></button>',
        ),
      }),
      C.moneyBars({ label: 'Cash flow', rows: [{ name: 'Dec 2', out: 120, in: 340 }, { name: 'Dec 3', out: 0, in: 80 }] }),
      C.thumb({ src: TINY_GIF, alt: 'Square large open', ratio: '1x1', cls: 'lg', open: true }),
      C.thumb({ src: TINY_GIF, alt: 'Hover thumb', state: 'hover', meta: '100x100' }),
      C.thumb({ src: TINY_GIF, alt: 'Focus thumb', state: 'focus' }),
      C.lightbox({ src: TINY_GIF, alt: 'Preview image', meta: '1440 x 900' }),
      C.range2({ id: prefix + '-r1', label: 'Range', min: 0, max: 100, step: 5, lo: 20, hi: 80, unit: 's' }),
      C.range2({ id: prefix + '-r2', label: 'Disabled range', min: 0, max: 100, step: 5, lo: 10, hi: 50, disabled: true }),
      C.docEditor({ id: prefix + '-de1', label: 'Editor', value: 'Hello', max: 100, help: 'Help', state: 'hover' }),
      C.docEditor({ id: prefix + '-de1f', label: 'Focus', value: 'Hello', state: 'focus' }),
      C.docEditor({ id: prefix + '-de2', label: 'Over', value: 'Too long text', max: 4 }),
      C.docEditor({ id: prefix + '-de3', label: 'Read-only', value: 'Locked', readonly: true }),
      C.versionRow(true),
      C.versionRow(false),
      C.barChart({
        id: prefix + '-bc-grp',
        caption: 'Grouped chart',
        colHead: 'day',
        ticks: [0, 5, 10],
        grouped: true,
        busy: 'Updating',
        extraRows: [['Total', [6, 8]]],
        cols: [{ label: 'Dec 2' }, { label: 'Dec 3', today: true }],
        series: [{ name: 'Claude', cls: 's1', identity: 'claude' }, { name: 'Codex', cls: 's2', identity: 'codex' }],
        rows: [[2, 4], [4, 4]],
      }),
      C.latMeter({ state: 'live', link: 'fold', live: false }),
      C.latMeter({ state: 'warning', link: 'fold', live: false }),
      C.latMeter({ state: 'stale', link: 'fold', live: false }),
      C.latMeter({ state: 'offline', link: 'fold', live: false }),
      C.latStrip({ state: 'live', open: false, id: prefix + '-ls1' }),
      C.latStrip({ state: 'warning', open: true, id: prefix + '-ls2' }),
      C.latStrip({ state: 'stale', open: false, id: prefix + '-ls3' }),
      C.latChip({ link: 'laptop-1', live: false, cls: 'on-link' }),
      C.latChip({ link: 'laptop-2', live: false, cls: 'on-link stack' }),
      C.latChip({ link: 'edge', live: false, cls: 'on-link mid' }),
      C.latChip({ link: 'fold', live: false, num: true, cls: 'on-link' }),
    ].join('\n');

    const vp = container.ownerDocument.createElement('div');
    vp.className = `vp w-${width}`;
    vp.dataset.w = String(width);
    if (touch) vp.setAttribute('data-touch', '');
    vp.style.width = `${width}px`;
    vp.innerHTML = `<div class="page">${html}</div>`;
    container.append(vp);
  };

  renderKit('gal-m', 1440, false);
  renderKit('gal-t', 411, true);

  if (C.scrollArea) {
    const { vp: probe } = addStateBlock(container, 'current-kit-states', [
      C.wbTabs('work', { live: true }),
      `<span class="kr r-concierge">${C.rm('◈')}OM Hermes</span>`,
      C.scrollArea({ id: 'gallery-scroll-hover', label: 'Hover rails',
        body: C.raw('<div style="width:1600px;height:120px">Scrollable sample</div>'),
        viewAttrs: C.raw('style="height:48px"') }),
      C.scrollArea({ id: 'gallery-scroll-drag', label: 'Active rails', axis: 'x',
        body: C.raw('<div style="width:1600px;height:120px">Scrollable sample</div>'),
        viewAttrs: C.raw('style="height:48px"') }),
      C.copyBtn({ label: 'Copy success', attrs: C.raw('data-gallery-copy="ok"') }),
      C.copyBtn({ label: 'Copy failure', attrs: C.raw('data-gallery-copy="fail"') }),
      '<section class="panel" data-mem-box><div class="mem-row"><span class="mn">Example service</span></div>'
        + '<div class="panel-foot"><span data-mem-cadence>Every 5 min</span><button type="button" data-mem-more>Show more</button></div></section>',
      '<section class="panel is-empty-quiet"><p class="dash-quiet-line">No current Pod waits.</p></section>'
        + '<div class="data-row"><span class="dash-row-end">18m</span></div>',
      '<div class="tc-row"><span>Model</span><span class="tc-note">Approximate</span><span class="est-mark">≈</span></div>',
    ].join(''));
    C.scrollMount(probe);
    for (const [id, state] of [['gallery-scroll-hover', 'is-hover'], ['gallery-scroll-drag', 'is-drag']]) {
      for (const rail of probe.querySelectorAll(`#${id} .j3-sa-rail`)) rail.classList.add('is-shown', state);
    }
    C.copyFeedback(probe.querySelector('[data-gallery-copy="ok"]'), true, { duration: 0 });
    C.copyFeedback(probe.querySelector('[data-gallery-copy="fail"]'), false, { duration: 0 });
  }

  // Mount real AgentMap instances at desktop (with drawer + selection + folded) and narrow touch (panning)
  const mountGalleryMap = (width, touch, cfg) => {
    const vp = container.ownerDocument.createElement('div');
    vp.className = `vp w-${width}`;
    vp.dataset.w = String(width);
    if (touch) vp.setAttribute('data-touch', '');
    vp.style.width = `${width}px`;
    vp.innerHTML = '<div class="page"><div class="am-split" data-am-split><div class="am-main"><div class="am3" data-identity="agent-map"></div><div class="am-sheet-pos" data-am-sheet></div></div></div></div>';
    container.append(vp);
    const el = vp.querySelector('.am3');
    const am = new A.AgentMap(el, {
      data: makeSyntheticFleet(),
      hb: 680,
      H: 793,
      chrome: 96,
      touch,
      live: false,
      ...cfg,
    });
    return { el, am };
  };

  const { am: mDesk } = mountGalleryMap(1440, false, {
    data: makeSyntheticFleet({
      includeExtraLanes: true,
      extraAnalysts: [
        {
          id: 'an-you',
          role: 'analyst',
          title: 'Waiting analyst',
          st: 'you',
          since: '16:08',
          model: 'Opus 4.6',
          effort: 'high',
          prov: 'claude',
        },
        {
          id: 'an-unk',
          role: 'analyst',
          title: 'Release planning',
          st: 'unknown',
          since: '14:20',
          model: 'Opus 4.6',
          effort: 'high',
          prov: 'claude',
        },
      ],
    }),
    sel: 'b-a1',
    detail: 2,
    signals: [
      { from: 'director', to: 'lead-a', kind: 'dispatch', text: 'dispatch', t: 0.5 },
      { from: 'director', to: 'lead-b', kind: 'PASS', text: 'PASS', t: 0.4 },
    ],
  });
  mDesk.pill('lead-c', 'status', 'status', 0, 'director');
  // Trigger hover path highlight on a node edge
  const sampleNode = mDesk.els.get('b-b1');
  if (sampleNode) {
    mDesk.sel = null;
    mDesk.onHover(sampleNode);
  }
  mountGalleryMap(411, true, { sel: 'b-a1', detail: 1 });
  // Compact folded map to produce .is-more and .is-tile and .is-inside pill
  const { am: mFold } = mountGalleryMap(411, true, { hb: 260, H: 460 });
  mFold.pill('lead-a', 'dispatch', 'inside', 0, 'lead-a');
}
