'use strict';
// The OM Browser engine: one Playwright connection to the owner's persistent Chromium, shared by
// the embedded Playwright MCP sessions and the engine's own raw CDP mechanisms. The browser, its
// default context and its pages belong to the owner: the engine never closes or crashes the
// browser, never disposes the default context, never redirects downloads, never creates a context
// unless the controller asks for one through cdp.send, and on shutdown or crash only disconnects.

const path = require('node:path');
const { refused, failed, invalid, ERR, RpcError } = require('./rpc');
const { Sessions, serverBrowser, assertInternals } = require('./cdp');
const { cdpRefusal } = require('./policy');
const { McpSessions } = require('./mcp');
const { Downloads } = require('./downloads');
const { Extensions } = require('./extensions');
const { Pages, flattenTree, leafSha256, httpsHost } = require('./pages');
const env = require('./env');
const redact = require('./redact');

const ENGINE_VERSION = require('../package.json').version;
const EVENT_TARGET_TYPES = new Set(['page', 'tab', 'service_worker', 'shared_worker', 'worker', 'background_page']);
const KEPT_SESSION_IDLE_MS = 5 * 60_000;
// How long a page without a process may take to come back before the attach is tried without it.
const REOPEN_MS = 8000;
// Documents whose network address the engine keeps (page.login_fields remote_address), oldest dropped first.
const MAX_ADDRESSES = 4096;
// The response security states of a document that loaded although its certificate has an error.
const INSECURE = new Set(['insecure', 'insecure-broken']);

const EXIT = Object.freeze({ OK: 0, FATAL: 1, USAGE: 2, CONNECTION_LOST: 3 });

function requireString(v, name) {
  if (typeof v !== 'string' || !v) throw invalid(`${name} must be a non-empty string`);
  return v;
}

function requireAbsolute(v, name) {
  requireString(v, name);
  if (!path.isAbsolute(v)) throw invalid(`${name} must be an absolute path`);
  return v;
}

const sleep = ms => new Promise(r => setTimeout(r, ms));

// For the journal: never a full address.
function pageHost(address) {
  try { const u = new URL(address); return u.host || u.protocol; } catch { return 'an unknown address'; }
}

// Before Playwright attaches: on the one shared pipe Chromium keeps whatever an earlier client left
// (its root auto-attach, which hides every existing page from the next client; stale sessions; target
// discovery). Reset that, and find pages whose renderer does not answer: each one blocks
// Playwright's attach. An open JavaScript dialog or a hung page can hold unsent input, so it is only
// reported. Chromium calls two kinds of page crashed. A tab that session restore has not loaded yet
// still holds its page and typed text: going to its current history entry loads it as a click on the
// tab does, and starts at once. On a page whose process was killed that does nothing; there its address
// is opened again, once per connect, with Page.navigate: Page.reload would send a form a second time.
async function preflight(utilsBundle, endpoint, timeoutMs, diag = () => {}) {
  const ws = new utilsBundle.ws(endpoint, { perMessageDeflate: false, maxPayload: 256 * 1024 * 1024 });
  await new Promise((resolve, reject) => {
    const t = setTimeout(() => reject(failed('connect_failed', 'could not reach the browser endpoint')), timeoutMs);
    ws.once('open', () => { clearTimeout(t); resolve(); });
    ws.once('error', () => { clearTimeout(t); reject(failed('connect_failed', 'could not reach the browser endpoint')); });
  });
  let id = 0;
  const pending = new Map();
  const seen = new Set();        // sessionId + ' ' + method of every event
  ws.on('message', data => {
    let m;
    try { m = JSON.parse(data.toString()); } catch { return; }
    if (m.method) seen.add(`${m.sessionId} ${m.method}`);
    if (m.id && pending.has(m.id)) { const p = pending.get(m.id); pending.delete(m.id); m.error ? p.reject(new Error(m.error.message)) : p.resolve(m.result); }
  });
  const send = (method, params = {}, sessionId, ms = 5000) => new Promise((resolve, reject) => {
    const i = ++id;
    const t = setTimeout(() => { pending.delete(i); reject(Object.assign(new Error('timeout'), { timeout: true })); }, ms);
    pending.set(i, { resolve: r => { clearTimeout(t); resolve(r); }, reject: e => { clearTimeout(t); reject(e); } });
    ws.send(JSON.stringify({ id: i, method, params, ...(sessionId ? { sessionId } : {}) }));
  });
  const report = { detached_sessions: 0, unresponsive: [] };
  const answers = (sid, ms) => send('Runtime.evaluate', { expression: '0', returnByValue: true }, sid, ms).then(() => true, e => !e.timeout);
  try {
    await send('Target.setAutoAttach', { autoAttach: false, waitForDebuggerOnStart: false, flatten: true });
    const { targetInfos } = await send('Target.getTargets');
    const { targetInfo: browserTarget } = await send('Target.getTargetInfo');
    for (const t of [...targetInfos.filter(x => x.attached), browserTarget]) {
      for (let i = 0; i < 16; i++) {
        try { await send('Target.detachFromTarget', { targetId: t.targetId }); report.detached_sessions++; } catch { break; }
      }
    }
    await send('Target.setDiscoverTargets', { discover: false }).catch(() => {});
    const pages = (await send('Target.getTargets')).targetInfos.filter(t => t.type === 'page');
    const stuck = (t, state) => {
      report.unresponsive.push({ target_id: t.targetId, url: t.url, title: t.title });
      diag(`page on ${pageHost(t.url)} blocks the attach: ${state}`);
    };
    const revive = async (t, sid) => {
      if (await answers(sid, 1500)) return;
      // Chromium itself answers this one, and says first when the page has no process.
      await send('Inspector.enable', {}, sid, 1500).catch(() => {});
      if (!seen.has(`${sid} Inspector.targetCrashed`)) return stuck(t, 'not answering (an open dialog, a hung page or a slow server)');
      send('Page.enable', {}, sid).catch(() => {});          // for the event below; a dead page never replies
      let started = false;
      try {
        const { entries, currentIndex } = await send('Page.getNavigationHistory', {}, sid, 1500);
        await send('Page.navigateToHistoryEntry', { entryId: entries[currentIndex].id }, sid, 1500);
        for (const end = Date.now() + 1000; !started && Date.now() < end; await sleep(20)) started = seen.has(`${sid} Page.frameStartedNavigating`);
      } catch { return stuck(t, 'no process, and its history did not answer'); }
      if (!started) send('Page.navigate', { url: t.url }, sid, REOPEN_MS).catch(() => {});
      for (const end = Date.now() + REOPEN_MS; Date.now() < end; await sleep(50)) {
        if (await answers(sid, 1000)) return diag(`page on ${pageHost(t.url)} ${started ? 'was restored but not loaded: loaded' : 'had crashed: opened again'}`);
      }
      stuck(t, started ? 'restored, and does not answer after it was loaded' : 'crashed, and does not answer after it was opened again');
    };
    await Promise.all(pages.map(async t => {
      let sid;
      try { ({ sessionId: sid } = await send('Target.attachToTarget', { targetId: t.targetId, flatten: true })); } catch { return; }
      await revive(t, sid);
      await send('Target.detachFromTarget', { sessionId: sid }).catch(() => {});
    }));
  } finally {
    await new Promise(resolve => { ws.once('close', resolve); ws.close(); setTimeout(resolve, 1000).unref(); });
  }
  return report;
}

class Engine {
  constructor({ notify, diag, modulesDir, exit, instance = 'main' }) {
    if (instance !== 'main') throw invalid('unknown engine instance');
    this.notify = notify;
    this.diag = diag;
    this.modulesDir = modulesDir;
    this.exit = exit;
    this.state = 'idle';
    this.kept = new Map();         // cdp.send keep:true sessions, by target
    this.watchers = new Map();     // page or iframe target -> watcher session (navigations, document responses)
    this.watchReady = new Map();   // enabled watcher -> target type; initial watchers may precede Pages setup
    this.httpsErrors = new Map(); // target -> loader of a pending/confirmed HTTPS error document
    // frameId + '\n' + loaderId -> {address, target, certError, state, leaf}: this document's connected address and
    // certificate observation. A leaf lookup is pending synchronously with the response, before any asynchronous work.
    this.addresses = new Map();
    this.dialogs = new Map();      // page target -> { dialog, info }
    this.createdContexts = new Set();
    this.protectedContexts = new Set();
    this._cdpBrowserOpening = null;
    this.holds = new Map();        // page target -> [{ release, timer }] for filled values
    this.muteTargetEvents = true;
  }

  // ---- lifecycle -------------------------------------------------------------------------------

  async init(p) {
    if (this.state === 'connected' || this.state === 'connecting') throw refused('already_initialized');
    if (this.state !== 'idle') throw refused('not_restartable', 'start a new engine process');
    const endpoint = requireString(p.endpoint, 'endpoint');
    if (!/^(ws\+unix|wss?):\/\//.test(endpoint)) throw invalid('endpoint must be a ws+unix://, ws:// or wss:// URL');
    const downloadsDir = requireAbsolute(p.downloads_dir, 'downloads_dir');
    const outputDir = requireAbsolute(p.output_dir, 'output_dir');
    const cacheDir = requireAbsolute(p.cache_dir, 'cache_dir');
    if (!Array.isArray(p.allowed_tools) || p.allowed_tools.some(t => typeof t !== 'string')) throw invalid('allowed_tools must be a list of tool names');
    if (p.mcp_capabilities !== undefined && (!Array.isArray(p.mcp_capabilities) || p.mcp_capabilities.some(t => typeof t !== 'string'))) throw invalid('mcp_capabilities must be a list');
    const connectTimeout = Number.isInteger(p.connect_timeout_ms) && p.connect_timeout_ms > 0 ? p.connect_timeout_ms : 30_000;

    this.state = 'connecting';
    try {
      this.dirs = env.applyDirs({ cacheDir, outputDir });
      const { loadModules } = require('./modules');
      this.mods = loadModules(this.modulesDir);
      this.endpoint = endpoint;

      const pre = await preflight(this.mods.utilsBundle, endpoint, connectTimeout, this.diag);
      if (pre.unresponsive.length)
        this.notify('event.connection', { state: 'blocked', reason: 'unresponsive_pages', targets: pre.unresponsive });

      try {
        this.browser = await this.mods.playwright.chromium.connectOverCDP(endpoint, {
          noDefaults: true, isLocal: true, artifactsDir: this.dirs.artifacts, timeout: connectTimeout,
        });
      } catch (e) {
        this.diag(`connectOverCDP failed: ${String(e && e.message).split('\n')[0]}`);
        throw failed(pre.unresponsive.length ? 'connect_blocked' : 'connect_failed',
          pre.unresponsive.length ? 'pages with an open dialog (or a hung or crashed renderer) block the attach' : 'could not attach to the browser',
          { unresponsive: pre.unresponsive });
      }
      this.context = this.browser.contexts()[0];
      // First thing after attaching: keep JavaScript dialogs open for whoever handles them.
      this.context.on('dialog', d => this._dialogOpened(d));
      this.context.on('dialogclosed', d => this._dialogClosed(d));
      this.browser.on('disconnected', () => this._disconnected());

      this.cr = serverBrowser(this.browser);
      assertInternals(this.cr);
      this.sessions = new Sessions(this.cr);
      this.control = await this.sessions.browserSession('control');
      const version = await this.control.send('Browser.getVersion');
      const contexts = await this.control.send('Target.getBrowserContexts');
      this.defaultContextId = contexts.defaultBrowserContextId || null;

      this.downloads = new Downloads({ dir: downloadsDir, emit: d => this.notify('event.download', d) });
      this.control.on('Browser.downloadWillBegin', q => this.downloads.willBegin(q));
      this.control.on('Browser.downloadProgress', q => this.downloads.progress(q));
      await this._armDownloadEvents();
      const reconciled = this.downloads.reconcile();

      this.control.on('Target.targetCreated', q => this._targetCreated(q.targetInfo));
      this.control.on('Target.targetInfoChanged', q => this._targetEvent('changed', q.targetInfo));
      this.control.on('Target.targetDestroyed', q => this._targetDestroyed(q.targetId));
      await this.control.send('Target.setDiscoverTargets', { discover: true });

      this.extensions = new Extensions({ control: this.control, isTarget: id => this._targetInfo(id), resolveTab: id => this._resolveTab(id), diag: this.diag });
      await this.extensions.startCapture(await this.sessions.browserSession('service-workers'));

      this.mcp = new McpSessions({
        mcp: this.mods.mcp, coreBundle: this.mods.coreBundle, getContext: () => this.context, outputDir: this.dirs.mcp,
        allowedTools: p.allowed_tools, capabilities: p.mcp_capabilities, notify: this.notify, diag: this.diag,
      });
      this.pages = new Pages({ control: this.control, isTarget: id => this._targetInfo(id), captureActive: () => this._captureActive(),
        onFilled: (targetId, release) => this._holdFilled(targetId, release), addressOf: (f, l) => this.addressOf(f, l),
        certificateOf: (f, l) => this.certificateOf(f, l), diag: this.diag });

      const product = version.product || '';
      this.version = {
        browser_version: product.includes('/') ? product.slice(product.indexOf('/') + 1) : product,
        product, protocol_version: version.protocolVersion, revision: version.revision || null,
        engine_version: ENGINE_VERSION, playwright_core: this.mods.versions.playwright_core, playwright_mcp: this.mods.versions.mcp,
      };
      this.state = 'connected';
      for (const [targetId, type] of this.watchReady) this._inspectWatched(targetId, type).catch(() => {});
      this.muteTargetEvents = false;
      this.notify('event.connection', { state: 'connected', browser_version: this.version.browser_version });
      return { ...this.version, preflight: pre, reconciled_downloads: reconciled };
    } catch (e) {
      await this._teardown().catch(() => {});
      for (const map of [this.kept, this.watchers, this.watchReady, this.httpsErrors, this.dialogs, this.holds, this.addresses]) map.clear();
      this.cdpBrowser = null;
      this.state = 'idle';
      if (e instanceof RpcError) throw e;
      this.diag(`engine.init: ${e && (e.code || e.name)}: ${String(e && e.message).split('\n')[0]}`);
      throw failed(e && e.code === 'modules_missing' ? 'modules_missing' : 'init_failed', 'engine.init failed',
        e && e.code === 'modules_missing' && e.mismatch ? { mismatch: true } : undefined);
    }
  }

  _ready() {
    if (this.state !== 'connected') throw new RpcError(ERR.NOT_READY, `engine is ${this.state}`, { state: this.state });
  }

  async status() {
    const out = { state: this.state, engine_version: ENGINE_VERSION };
    if (this.state !== 'connected') return out;
    const { targetInfos } = await this.control.send('Target.getTargets');
    return {
      ...out, endpoint: this.endpoint, ...this.version, connected: this.browser.isConnected(),
      targets: targetInfos.filter(t => t.type === 'page').map(t => ({ target_id: t.targetId, type: t.type, url: t.url, title: t.title })),
      mcp_sessions: this.mcp.list(), cdp_sessions_open: this.sessions.count(), kept_cdp_targets: [...this.kept.keys()],
      open_dialogs: this.dialogs.size, downloads: this.downloads.items.size, created_contexts: [...this.createdContexts],
      capture_active: this._captureList(),
    };
  }

  // Calling Browser.setDownloadBehavior on the default browser context permanently replaces
  // ChromeDownloadManagerDelegate with DevToolsDownloadManagerDelegate, which does not override
  // ChooseSavePath and silently disables "Save page as" (#429). Arming BrowserHandler's
  // handler-wide download events through a temporary disposable context keeps download events
  // active for the default profile without touching its DownloadManagerDelegate.
  async _armDownloadEvents() {
    const created = await this.control.send('Target.createBrowserContext', { disposeOnDetach: true });
    const browserContextId = created && created.browserContextId;
    if (!browserContextId || browserContextId === this.defaultContextId) {
      throw failed('download_events_unavailable', 'could not create a temporary browser context to arm download events');
    }
    try {
      await this.control.send('Browser.setDownloadBehavior', {
        behavior: 'deny', browserContextId, eventsEnabled: true,
      });
    } finally {
      await this.control.send('Target.disposeBrowserContext', { browserContextId }, 5_000)
        .catch(err => this.diag(`download-events context cleanup failed: ${err && (err.code || err.message || 'error')}`));
    }
    this.diag('download events armed via temporary browser context');
  }

  // Disconnect only. Leaves no session or auto-attach behind on the pipe; detaching control
  // disables its BrowserHandler download events without touching the default DownloadManagerDelegate.
  async shutdown() {
    if (this.state === 'shutting_down') return { ok: true };
    const wasConnected = this.state === 'connected';
    this.state = 'shutting_down';
    if (wasConnected) await this._teardown();
    return { ok: true };
  }

  async _teardown() {
    const step = async (what, fn) => {
      try { await Promise.race([fn(), new Promise((_, r) => setTimeout(() => r(new Error('timeout')), 5000))]); } catch (e) { this.diag(`shutdown: ${what}: ${e && e.message}`); }
    };
    if (this.mcp) await step('mcp sessions', () => this.mcp.closeAll());
    for (const k of this.kept.values()) clearTimeout(k.timer);
    if (this.control && !this.control.closed) {
      await step('target discovery', () => this.control.send('Target.setDiscoverTargets', { discover: false }));
    }
    if (this.extensions && this.extensions.sw && !this.extensions.sw.closed)
      await step('service worker auto-attach', () => this.extensions.sw.send('Target.setAutoAttach', { autoAttach: false, waitForDebuggerOnStart: false, flatten: true }));
    if (this.sessions) await step('engine sessions', () => this.sessions.detachAll());
    if (this.cr && this.browser && this.browser.isConnected()) {
      // Playwright's own attachments: its root auto-attach and its newCDPSession root.
      await step('playwright auto-attach', () => this.cr._session.send('Target.setAutoAttach', { autoAttach: false, waitForDebuggerOnStart: false, flatten: true }));
      if (this.cr._clientRootSessionPromise)
        await step('playwright client root session', async () => {
          const root = (await this.cr._clientRootSessionPromise)._session;
          await this.cr._session.send('Target.detachFromTarget', { sessionId: root._sessionId });
        });
    }
    if (this.browser) await step('disconnect', () => this.browser.close());
  }

  _disconnected() {
    if (this.state === 'shutting_down' || this.state === 'idle' || this.state === 'connecting') return;
    this.state = 'disconnected';
    this.notify('event.connection', { state: 'disconnected', reason: 'cdp_connection_lost' });
    this.exit(EXIT.CONNECTION_LOST);
  }

  // ---- targets and events ----------------------------------------------------------------------

  async _targetInfo(targetId) {
    const { targetInfos } = await this.control.send('Target.getTargets', { filter: [{}] });
    return targetInfos.find(t => t.targetId === targetId) || null;
  }

  _targetEvent(change, info) {
    if (this.muteTargetEvents || !info || !EVENT_TARGET_TYPES.has(info.type)) return;
    this.notify('event.target', { change, target_id: info.targetId, type: info.type, url: info.url, title: info.title, opener_id: info.openerId || null });
  }

  _targetCreated(info) {
    // A tab that a tab holding a filled value opened (a login form with target=_blank posts into it) gets the
    // opener's redaction holds: its request log carries the submitted form.
    for (const h of (info && info.openerId && this.holds.get(info.openerId)) || [])
      this._holdFilled(info.targetId, h.release.share());
    this._targetEvent('created', info);
    if (info.type === 'page' || info.type === 'iframe') this._watch(info.targetId, info.type);
  }

  _targetDestroyed(targetId) {
    this.httpsErrors.delete(targetId);
    this.watchReady.delete(targetId);
    if (!this.muteTargetEvents) this.notify('event.target', { change: 'destroyed', target_id: targetId });
    const w = this.watchers.get(targetId);
    if (w) { this.watchers.delete(targetId); w.detach(); }
    const k = this.kept.get(targetId);
    if (k) { clearTimeout(k.timer); this.kept.delete(targetId); k.session.detach(); }
    this.dialogs.delete(targetId);
    for (const [key, a] of this.addresses) if (a.target === targetId) this.addresses.delete(key);
    for (const h of this.holds.get(targetId) || []) { clearTimeout(h.timer); h.release(); }
    this.holds.delete(targetId);
  }

  // A filled value stays redacted from everything the engine writes while its tab may still show
  // it: until the tab closes, at most HOLD_MS.
  _holdFilled(targetId, release) {
    const h = { release, timer: null };
    h.timer = setTimeout(() => {
      release();
      const list = this.holds.get(targetId) || [];
      if (list.includes(h)) list.splice(list.indexOf(h), 1);
    }, redact.HOLD_MS);
    h.timer.unref();
    if (!this.holds.has(targetId)) this.holds.set(targetId, []);
    this.holds.get(targetId).push(h);
  }

  // A watcher per page: main-frame navigations with their loaderId. A watcher per page and per out-of-process iframe:
  // every document response, for the address it came from.
  async _watch(targetId, type = 'page') {
    if (this.watchers.has(targetId) || this.state === 'shutting_down') return;
    this.watchers.set(targetId, null);
    let s;
    try { s = await this.control.attachChild(targetId, type + '-watch'); } catch { this.watchers.delete(targetId); return; }
    if (!this.watchers.has(targetId) || this.state === 'shutting_down') { s.detach(); return; }
    this.watchers.set(targetId, s);
    const enabling = [];
    if (type === 'page') {
      s.on('Page.frameNavigated', q => {
        if (q.frame && !q.frame.parentId) {
          this._mainFrame(targetId, q.frame);
          this.notify('event.navigation', { target_id: targetId, frame_id: q.frame.id, url: q.frame.url + (q.frame.urlFragment || ''),
            ...(q.frame.unreachableUrl ? { unreachable_url: q.frame.unreachableUrl } : {}), loader_id: q.frame.loaderId });
          // An error page for an https URL may be a certificate interstitial (PES #149 R12 c): the controller is told
          // what Chromium shows for it.
          if (typeof q.frame.url === 'string' && q.frame.url.startsWith('chrome-error://') && httpsHost(q.frame.unreachableUrl))
            this._interstitial(targetId).catch(() => {});
          // A response can predate Network.enable while its commit follows Page.enable. Scan that document too.
          else if (httpsHost(q.frame.url)) this._inspectWatched(targetId, type).catch(() => {});
        }
      });
      // A page whose renderer is busy answers later; nothing waits for it.
      enabling.push(s.send('Page.enable', {}, 10 * 60_000).catch(() => {}));
    }
    // The address Chromium reached each document at (PES #149 R12): the controller fills a plain http frame only when
    // it is private, and has no network to look a name up itself. Bodies are not kept for this session (buffers 0).
    // If Network.enable fails, no address is known and such a frame is never filled (address_unknown).
    // A page's records go with the page; an out-of-process iframe's stay when its target goes (a frame that moves
    // back into its parent's process ends the iframe target, and the document it moved with is still shown).
    s.on('Network.responseReceived', q => this._documentResponse(type === 'page' ? targetId : null, q, s, targetId, type));
    enabling.push(s.send('Network.enable', { maxTotalBufferSize: 0, maxResourceBufferSize: 0 }, 10 * 60_000).catch(() => {}));
    await Promise.all(enabling);
    if (this.watchers.get(targetId) !== s) return;
    if (type === 'page') {
      const tree = await s.send('Page.getFrameTree').catch(() => null);
      if (this.watchers.get(targetId) !== s) return;
      if (tree?.frameTree?.frame) this._mainFrame(targetId, tree.frameTree.frame);
    }
    this.watchReady.set(targetId, type);
    await this._inspectWatched(targetId, type).catch(() => {});
  }

  // Target.createTarget {url} may finish its response before its watcher attaches. Verify what is already there
  // after both domains enable, as on reconnect. No observed response means no connected address: the guard closes
  // an error document even when Chromium remembers a decision for it (B2). Pending response lookups report themselves.
  async _inspectWatched(watched, type) {
    if (!this.pages || this.state !== 'connected' || !this.watchReady.has(watched)) return;
    const targetId = type === 'page' ? watched : await this._pageOf(watched);
    if (!targetId) return;
    const { documents } = await this.certificateDocuments({ target_id: targetId });
    for (const doc of documents) if (doc.certificate_error === true && doc.certificate_state === 'error') {
      const record = this.addresses.get(doc.frame_id + '\n' + doc.loader_id);
      if (record && !record.reported) {
        record.reported = true;
        this.notify('event.certificate', { ...doc, state: 'loaded', error: null });
      }
    }
    await this._interstitial(targetId);
  }

  _mainFrame(targetId, frame) {
    if (typeof frame.url === 'string' && frame.url.startsWith('chrome-error://') && httpsHost(frame.unreachableUrl))
      this.httpsErrors.set(targetId, frame.loaderId);
    else this.httpsErrors.delete(targetId);
  }

  // Network.responseReceived of a document (a page's or a frame's, whichever session reports it): its remote address,
  // keyed by (frameId, loaderId), so the address belongs to that very document and to no later one. An IPv6 address is
  // kept without brackets. Nothing else of the response (headers, URL) is kept.
  // A document that loaded although its certificate has an error (an https response Chromium marks insecure: a decision
  // to proceed exists for its host) is recorded so, and reported (event.certificate, state loaded) with its host and its
  // leaf's SHA-256: the controller checks it against the Password Manager's ledger (PES #149 R12 c).
  _documentResponse(targetId, q, session, watched, type) {
    if (!q || q.type !== 'Document' || typeof q.frameId !== 'string' || typeof q.loaderId !== 'string' || !q.loaderId) return;
    const raw = q.response && typeof q.response.remoteIPAddress === 'string' ? q.response.remoteIPAddress : '';
    const address = raw.replace(/^\[(.*)\]$/, '$1') || null;
    const host = httpsHost(q.response && q.response.url);
    const certError = !host ? false : INSECURE.has(q.response.securityState) ? true
      : q.response.securityState === 'secure' ? false : null;
    const key = q.frameId + '\n' + q.loaderId;
    this.addresses.delete(key);
    const record = { address, target: targetId, certError, leaf: null,
      state: certError ? 'pending' : certError === false ? 'secure' : 'unknown' };
    this.addresses.set(key, record);             // synchronous: pending is never ordinary HTTPS
    while (this.addresses.size > MAX_ADDRESSES) this.addresses.delete(this.addresses.keys().next().value);
    if (certError) {
      if (session) this._certDocument(session, watched, type, q, host, record).catch(() => { record.state = 'error'; });
      else record.state = 'error';
    }
  }

  // The remote address of a frame's document, or null when Chromium reported none (or the engine did not see it).
  addressOf(frameId, loaderId) {
    const a = this.addresses.get(frameId + '\n' + loaderId);
    return a && typeof a.address === 'string' ? a.address : null;
  }

  // A frame document's certificate observation and leaf; unseen/unverifiable documents stay unknown.
  certificateOf(frameId, loaderId) {
    const a = this.addresses.get(frameId + '\n' + loaderId);
    return { certificate_error: a ? a.certError : null, certificate_state: a ? a.state : 'unknown',
      leaf_sha256: a ? a.leaf : null };
  }

  // ---- certificates (PES #149 R12 c) -----------------------------------------------------------

  // A main frame that committed an error page: when it is a certificate interstitial, the controller learns its host,
  // error and leaf (page.certificate), for the policy window, the agents' backstop and the owner's panel.
  async _interstitial(targetId) {
    if (!this.pages || this.state !== 'connected') return;
    await this.certificate({ target_id: targetId });
  }

  async certificate({ target_id: targetId }) {
    const now = await this.pages.certificate({ target_id: targetId });
    if (this.httpsErrors.has(targetId) && this.httpsErrors.get(targetId) === now.loader_id) {
      if (now.interstitial)
        this.notify('event.certificate', { state: 'interstitial', target_id: targetId, frame_id: targetId, main_frame: true,
          loader_id: now.loader_id, host: now.host, error: now.error, leaf_sha256: now.leaf_sha256 });
      else if (now.document_verified === true) {
        this.httpsErrors.delete(targetId);
        this.notify('event.certificate', { state: 'none', target_id: targetId, loader_id: now.loader_id });
      }
    }
    return now;
  }

  // A document with a certificate error loaded: its leaf from Network.getCertificate on the session that saw it (a
  // main frame's from the tab's visible security state when that gives none), and the tab it belongs to (an
  // out-of-process iframe's page, through its parent frames). The leaf or the tab may be unknown (null).
  async _certDocument(session, watched, type, q, host, record) {
    let leaf = null;
    const current = async () => {
      const frames = flattenTree((await session.send('Page.getFrameTree')).frameTree, null, watched, []);
      return frames.some(f => f.frame_id === q.frameId && f.loader_id === q.loaderId);
    };
    try {
      if (await current()) {
        const r = await session.send('Network.getCertificate', { origin: new URL(q.response.url).origin }, 5000);
        leaf = leafSha256(r && Array.isArray(r.tableNames) ? r.tableNames[0] : null);
      }
    } catch { /* no certificate for that origin */ }
    const main = type === 'page' && q.frameId === watched;
    if (!leaf && main && this.pages) {
      const now = await this.pages.certificate({ target_id: watched }).catch(() => ({}));
      if (now.loader_id === q.loaderId && now.host === host && now.certificate_error === true) leaf = now.leaf_sha256 || null;
    }
    if (!await current().catch(() => false)) leaf = null;   // never assign a later document's leaf to this one
    if (this.addresses.get(q.frameId + '\n' + q.loaderId) !== record) return;
    record.leaf = leaf;
    record.state = 'error';
    record.reported = true;
    const page = type === 'page' ? watched : await this._pageOf(watched).catch(() => null);
    this.notify('event.certificate', { state: 'loaded', target_id: page, frame_id: q.frameId, main_frame: main,
      loader_id: q.loaderId, host, error: null, leaf_sha256: leaf, remote_address: record.address });
  }

  // An engine missed the responses of documents already open. Verify each target's main document with Chromium's
  // visible security state; same-process subframes have no independent security observation and stay unknown until
  // reload. An error document with no observed connection address is still guarded (B4/B5).
  async certificateDocuments({ target_id: targetId }) {
    const { frames, sessions } = await this.pages._frames(targetId);
    const documents = [];
    try {
      for (const frame of frames) {
        const host = httpsHost(frame.url);
        if (!host) continue;
        const key = frame.frame_id + '\n' + frame.loader_id;
        let record = this.addresses.get(key);
        if (!record) {
          record = { address: null, target: targetId, certError: null, state: 'unknown', leaf: null };
          this.addresses.set(key, record);
          while (this.addresses.size > MAX_ADDRESSES) this.addresses.delete(this.addresses.keys().next().value);
        }
        if (record.state === 'unknown' && frame.frame_id === frame.host_target_id) {
          const session = sessions.get(frame.host_target_id);
          const now = await this.pages._certState(session, frame.host_target_id).catch(() => ({}));
          const after = flattenTree((await session.send('Page.getFrameTree')).frameTree, null, frame.host_target_id, []);
          if (!now.interstitial && now.host === host && now.loader_id === frame.loader_id
            && after.some(f => f.frame_id === frame.frame_id && f.loader_id === frame.loader_id)
            && this.addresses.get(key) === record && record.state === 'unknown' && typeof now.certificate_error === 'boolean') {
            record.certError = now.certificate_error;
            record.state = now.certificate_error ? 'error' : 'secure';
            record.leaf = now.leaf_sha256 || null;
          }
        }
        documents.push({ target_id: targetId, frame_id: frame.frame_id, main_frame: !frame.parent_frame_id,
          loader_id: frame.loader_id, host, remote_address: record.address, ...this.certificateOf(frame.frame_id, frame.loader_id) });
      }
    } finally { await this.pages._release(sessions); }
    return { target_id: targetId, documents };
  }

  // The tab an out-of-process iframe belongs to: its parent frame's host target, up to a page (nested iframes too).
  async _pageOf(targetId) {
    const { targetInfos } = await this.control.send('Target.getTargets');
    const byId = new Map(targetInfos.map(t => [t.targetId, t]));
    const hosts = new Map();            // frame id -> the target that hosts it
    for (const t of targetInfos.filter(x => x.type === 'page' || x.type === 'iframe')) {
      const s = await this.control.attachChild(t.targetId, 'frame-owner').catch(() => null);
      if (!s) continue;
      try {
        for (const f of flattenTree((await s.send('Page.getFrameTree')).frameTree, null, t.targetId, [])) hosts.set(f.frame_id, t.targetId);
      } catch { /* gone */ } finally {
        await s.detach();
      }
    }
    let current = targetId;
    for (let i = 0; i < 32 && current; i++) {
      const info = byId.get(current);
      if (!info) return null;
      if (info.type === 'page') return current;
      current = hosts.get(info.parentFrameId) || null;
    }
    return null;
  }

  async _resolveTab(targetId) {
    const info = await this._targetInfo(targetId);
    if (!info) return null;
    if (info.type === 'tab') return info.targetId;
    if (info.type !== 'page') throw refused('not_a_tab', 'tab_target_id must name a tab or a page');
    const { targetInfos: tabs } = await this.control.send('Target.getTargets', { filter: [{ type: 'tab' }] });
    for (const tab of tabs) {
      const s = await this.control.attachChild(tab.targetId, 'tab-resolve').catch(() => null);
      if (!s) continue;
      const children = [];
      s.on('Target.attachedToTarget', q => children.push(q.targetInfo.targetId));
      try {
        await s.send('Target.setAutoAttach', { autoAttach: true, waitForDebuggerOnStart: false, flatten: true });
        await new Promise(r => setTimeout(r, 50));
      } catch { /* tab went away */ }
      await s.detach();
      if (children.includes(targetId)) return tab.targetId;
    }
    return null;
  }

  // ---- dialogs ---------------------------------------------------------------------------------

  _pageTargetId(page) {
    try { return this.browser._connection.toImpl(page).delegate._targetId; } catch { return null; }
  }

  _dialogOpened(dialog) {
    // Registered so Playwright neither auto-dismisses nor auto-accepts; whoever handles it decides.
    const targetId = this._pageTargetId(dialog.page());
    const info = { target_id: targetId, type: dialog.type(), opened_at: new Date().toISOString() };
    if (dialog.type() === 'prompt') info.message_length = dialog.message().length;
    if (targetId) this.dialogs.set(targetId, { dialog, info });
    this.notify('event.dialog', { ...info, state: 'opened' });
  }

  _dialogClosed(dialog) {
    const targetId = this._pageTargetId(dialog.page());
    const entry = targetId && this.dialogs.get(targetId);
    if (entry && entry.dialog === dialog) this.dialogs.delete(targetId);
    this.notify('event.dialog', { target_id: targetId, type: dialog.type(), state: 'closed' });
  }

  listDialogs() {
    this._ready();
    return { dialogs: [...this.dialogs.values()].map(d => d.info) };
  }

  async handleDialog({ target_id: targetId, accept, prompt_text: promptText }) {
    this._ready();
    requireString(targetId, 'target_id');
    if (typeof accept !== 'boolean') throw invalid('accept must be true or false');
    if (promptText !== undefined && typeof promptText !== 'string') throw invalid('prompt_text must be a string');
    const entry = this.dialogs.get(targetId);
    if (!entry) throw refused('no_dialog');
    this.dialogs.delete(targetId);
    try {
      if (accept) await entry.dialog.accept(promptText); else await entry.dialog.dismiss();
    } catch {
      throw failed('dialog_gone', 'the dialog was already closed');
    }
    return { handled: true, type: entry.info.type, accepted: accept };
  }

  // ---- raw CDP ---------------------------------------------------------------------------------

  async cdpSend({ target, method, params, timeout_ms: timeoutMs, keep, expect_url: expectUrl, agent = false }) {
    this._ready();
    requireString(target, 'target');
    if (typeof agent !== 'boolean') throw invalid('agent must be a boolean');
    const backstop = () => { if (agent && this.httpsErrors.size) throw refused('certificate_interstitial'); };
    backstop();
    if (expectUrl !== undefined && typeof expectUrl !== 'string') throw invalid('expect_url must be a string');
    requireString(method, 'method');
    if (!/^[A-Z][A-Za-z]+\.[a-z][A-Za-z]*$/.test(method)) throw invalid('method must look like Domain.method');
    if (params !== undefined && (typeof params !== 'object' || params === null || Array.isArray(params))) throw invalid('params must be an object');
    const ms = Number.isInteger(timeoutMs) && timeoutMs > 0 ? Math.min(timeoutMs, 300_000) : 30_000;
    const deadline = Date.now() + ms;
    const remaining = (what) => {
      const rem = deadline - Date.now();
      if (rem <= 0) throw failed('timeout', `${what}: no reply within ${ms} ms`);
      return rem;
    };
    const withBudget = async (promise, what) => {
      const rem = remaining(what);
      let timer;
      const timeout = new Promise((_, reject) => {
        timer = setTimeout(() => reject(failed('timeout', `${what}: no reply within ${ms} ms`)), rem);
      });
      try { return await Promise.race([promise, timeout]); } finally { clearTimeout(timer); }
    };
    if (method === 'Target.createTarget' && params && params.browserContextId !== undefined) {
      const ctx = params.browserContextId;
      if (ctx !== this.defaultContextId && !this.protectedContexts.has(ctx)) {
        throw refused('forbidden_download_behavior');
      }
    }
    const refusal = cdpRefusal(method, params, { defaultContextId: this.defaultContextId });
    if (refusal) throw refused(refusal);

    let session;
    let ephemeral = false;
    if (target === 'browser') {
      if (!this.cdpBrowser || this.cdpBrowser.closed) {
        if (!this._cdpBrowserOpening) {
          this._cdpBrowserOpening = this.sessions.browserSession('cdp-browser')
            .then(s => { this.cdpBrowser = s; return s; })
            .finally(() => { this._cdpBrowserOpening = null; });
          this._cdpBrowserOpening.catch(() => {});
        }
        session = await withBudget(this._cdpBrowserOpening, method);
      } else {
        session = this.cdpBrowser;
      }
    } else if (this.kept.has(target) && !this.kept.get(target).session.closed) {
      session = this.kept.get(target).session;
      this._touchKept(target);
    } else {
      if (this.kept.has(target)) { clearTimeout(this.kept.get(target).timer); this.kept.delete(target); }
      if (!await this._targetInfo(target)) throw refused('target_gone');
      session = await this.control.attachChild(target, 'cdp');
      if (keep === true) { this.kept.set(target, { session, timer: null }); this._touchKept(target); } else ephemeral = true;
    }
    try {
      // The caller checked the target's URL before this call (the controller refuses browser and extension pages);
      // a page that navigated since (history.back() to a chrome: page) is refused right before the send (FINALB-7).
      if (expectUrl !== undefined && target !== 'browser') {
        const now = await this._targetInfo(target);
        if (!now) throw refused('target_gone');
        if (now.url !== expectUrl) throw refused('target_changed');
      }
      backstop();                          // attachment and URL verification may have learned of a warning
      const opts = method === 'Target.createBrowserContext' ? {
        onLateReply: late => {
          if (late && late.browserContextId && this.control && !this.control.closed) {
            this.control.send('Target.disposeBrowserContext', { browserContextId: late.browserContextId }, 5_000)
              .catch(err => this.diag(`late context cleanup failed: ${err && (err.code || err.name || 'error')}`));
          }
        },
      } : undefined;
      const result = await session.send(method, params || {}, remaining(method), opts);
      if (method === 'Target.createBrowserContext' && result && result.browserContextId) {
        const browserContextId = result.browserContextId;
        try {
          // Created (incognito) contexts still deny downloads here so disposable contexts do not prompt
          // through GTK's download UI; the earlier SIGABRT crash (#1210, measured in #420) was caused by
          // systemd's RestrictSUIDSGID=yes returning ENOSYS for openat2(2), which Arch's bubblewrap 0.13.1
          // (built with -D assume_kernel=6.18.0) requires when glycin decodes PNG/SVG icons — not by
          // CapabilityBoundingSet= / uid_map. Share one deadline across session setup + create + deny,
          // keep eventsEnabled:true so default-profile download tracking stays active, and require
          // confirmed denial before admitting Target.createTarget on any non-default context.
          await this.control.send('Browser.setDownloadBehavior', {
            behavior: 'deny', browserContextId, eventsEnabled: true,
          }, remaining(method));
          remaining(method);
        } catch (e) {
          if (this.control && !this.control.closed) {
            this.control.send('Target.disposeBrowserContext', { browserContextId }, 5_000)
              .catch(err => this.diag(`context download-deny cleanup failed: ${err && (err.code || err.name || 'error')}`));
          }
          throw e;
        }
        this.protectedContexts.add(browserContextId);
        this.createdContexts.add(browserContextId);
      }
      if (method === 'Target.disposeBrowserContext' && params && params.browserContextId) {
        this.createdContexts.delete(params.browserContextId);
        this.protectedContexts.delete(params.browserContextId);
      }
      return { result };
    } finally {
      if (ephemeral) await session.detach();
    }
  }

  _touchKept(target) {
    const k = this.kept.get(target);
    clearTimeout(k.timer);
    k.timer = setTimeout(() => { this.kept.delete(target); k.session.detach(); }, KEPT_SESSION_IDLE_MS);
    k.timer.unref();
  }

  async cdpDetach({ target }) {
    this._ready();
    requireString(target, 'target');
    const k = this.kept.get(target);
    if (!k) return { detached: false };
    clearTimeout(k.timer);
    this.kept.delete(target);
    await k.session.detach();
    return { detached: true };
  }

  // ---- capture guard for page.fill_secret ------------------------------------------------------

  _captureList() {
    const out = this.mcp ? this.mcp.activeCapture() : [];
    // Also Playwright's own state, in case a session that started a capture closed without stopping it.
    try { if (this.context && this.context.tracing && this.context.tracing._isTracing) out.push({ session: null, kind: 'tracing' }); } catch { /* not available */ }
    try {
      const dispatcherConnection = this.browser._connection.toImpl(this.browser._connection);
      const d = dispatcherConnection && dispatcherConnection._dispatcherByGuid.get(this.context._guid);
      if (d && d._recorderApp) out.push({ session: null, kind: 'recording' });
    } catch { /* not in-process */ }
    return out;
  }

  _captureActive() { return this._captureList().length > 0; }

  // ---- method table ----------------------------------------------------------------------------

  methods() {
    const ready = fn => async p => { this._ready(); return fn(p); };
    return {
      'engine.init': p => this.init(p),
      'engine.status': () => this.status(),
      'engine.shutdown': () => this.shutdown(),
      'mcp.open': ready(p => this.mcp.open(p)),
      'mcp.message': ready(p => this.mcp.message(p)),
      'mcp.close': ready(p => this.mcp.close(p)),
      'mcp.clear_exports': ready(p => this.mcp.clearExports(p.session, p.request_id)),
      'cdp.send': p => this.cdpSend(p),
      'cdp.detach': p => this.cdpDetach(p),
      'ext.load': ready(p => this.extensions.load(p)),
      'ext.reload': ready(p => this.extensions.reload(p)),
      'ext.uninstall': ready(p => this.extensions.uninstall(p)),
      'ext.list': ready(() => this.extensions.list()),
      'ext.trigger_action': ready(p => this.extensions.triggerAction(p)),
      'ext.sw_logs': ready(p => this.extensions.swLogs(p)),
      'downloads.list': ready(() => this.downloads.list()),
      'page.frames': ready(p => this.pages.frames(p)),
      'page.observe': ready(p => this.pages.observe(p)),
      'page.login_fields': ready(p => this.pages.login_fields(p)),
      'page.typed_password': ready(p => this.pages.typed_password(p)),
      'page.fill_secret': ready(p => this.pages.fill_secret(p)),
      'page.certificate': ready(p => this.certificate(p)),
      'page.certificate_documents': ready(p => this.certificateDocuments(p)),
      'page.cert_proceed': ready(p => this.pages.cert_proceed(p)),
      'page.submit': ready(p => this.pages.submit(p)),
      'page.clear_field': ready(p => this.pages.clear_field(p)),
      'page.dialogs': () => this.listDialogs(),
      'page.handle_dialog': p => this.handleDialog(p),
    };
  }
}

module.exports = { Engine, EXIT, preflight };
