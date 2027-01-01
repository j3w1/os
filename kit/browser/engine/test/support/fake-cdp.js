'use strict';
// A fake Chromium behind a fake pipe launcher, for the mocked unit tests: a WebSocket server on a
// Unix socket that accepts one client at a time, with ONE root state shared by every connection,
// the way the real pipe is one Chromium connection whatever the launcher's clients do. It speaks
// enough CDP for Playwright's connectOverCDP and for the engine's own mechanisms, and records
// every message it receives (fake.log) so tests can prove what did and did not reach the browser.

const http = require('node:http');
const fs = require('node:fs');
const crypto = require('node:crypto');

const DEFAULT_CONTEXT = 'DEFAULTCONTEXT0000000000000000000';
const BROWSER_TARGET = 'BROWSERTARGET000000000000000000';

class CdpError extends Error {
  constructor(message, code = -32000) { super(message); this.code = code; }
}

function defaultFilterMatch(type, filter) {
  const list = filter && filter.length ? filter : [{ type: 'browser', exclude: true }, { type: 'tab', exclude: true }, {}];
  for (const entry of list) {
    if (entry.type === undefined || entry.type === type) return !entry.exclude;
  }
  return false;
}

class FakeBrowser {
  constructor({ utilsBundle }) {
    this.utilsBundle = utilsBundle;
    this.targets = new Map();
    this.sessions = new Map();   // sessionId -> { id, targetId, parent, autoAttach, discover, downloads, autoChildren:Set }
    this.root = { id: '', targetId: BROWSER_TARGET, parent: null, autoAttach: null, discover: false, downloads: null, autoChildren: new Set() };
    this.log = [];
    this.extensions = new Map();
    this.contexts = new Map();   // executionContextId -> { sessionId, targetId, frameId }
    this.objects = new Map();
    this.nextId = 1;
    this.hooks = {};             // method -> (params, ctx) => result | undefined (override)
    this.client = null;
    this.connections = 0;
  }

  // ---- world ---------------------------------------------------------------------------------

  addTarget(t) {
    const { nodes = [], ...rest } = t;
    const target = {
      type: 'page', title: '', url: 'about:blank', browserContextId: DEFAULT_CONTEXT, frames: [],
      blocked: false, focused: null, ...rest, nodes: new Map(),
    };
    if (target.type === 'page' && !target.frames.length)
      target.frames = [{ id: target.targetId, url: target.url, securityOrigin: new URL(target.url).origin, loaderId: 'LOADER-' + target.targetId }];
    for (const n of nodes) target.nodes.set(n.backendNodeId, { value: '', ...n, state: { visible: true, disabled: false, readOnly: false, connected: true, ...(n.state || {}) } });
    this.targets.set(target.targetId, target);
    for (const s of this._allSessions()) {
      if (s.discover) this.emit(s.id, 'Target.targetCreated', { targetInfo: this.info(target) });
      if (s.autoAttach && s.targetId === BROWSER_TARGET && defaultFilterMatch(target.type, s.autoAttach.filter)) this._autoAttach(s, target);
    }
    return target;
  }

  removeTarget(targetId) {
    const target = this.targets.get(targetId);
    if (!target) return;
    this.targets.delete(targetId);
    for (const s of [...this.sessions.values()]) if (s.targetId === targetId) this._detach(s);
    for (const s of this._allSessions()) if (s.discover) this.emit(s.id, 'Target.targetDestroyed', { targetId });
  }

  info(t) {
    const attached = [...this.sessions.values()].some(s => s.targetId === t.targetId);
    const out = { targetId: t.targetId, type: t.type, title: t.title, url: t.url, attached, canAccessOpener: false, browserContextId: t.browserContextId };
    if (t.parentFrameId) out.parentFrameId = t.parentFrameId;
    if (t.openerId) out.openerId = t.openerId;
    return out;
  }

  frame(targetId, frameId) {
    const t = this.targets.get(targetId);
    return t && t.frames.find(f => f.id === frameId);
  }

  // ---- transport -----------------------------------------------------------------------------

  async start(socketPath) {
    this.socketPath = socketPath;
    try { fs.unlinkSync(socketPath); } catch { /* not there */ }
    this.server = http.createServer();
    this.wss = new this.utilsBundle.wsServer({ server: this.server });
    this.wss.on('connection', ws => {
      if (this.client) { ws.close(1013, 'one client at a time'); return; }
      this.client = ws;
      this.connections++;
      ws.on('message', data => this._onMessage(data.toString()));
      ws.on('close', () => { if (this.client === ws) this.client = null; });
    });
    await new Promise(r => this.server.listen(socketPath, r));
    return `ws+unix://${socketPath}:/devtools/browser`;
  }

  async stop() {
    if (this.client) this.client.terminate();
    await new Promise(r => this.wss.close(() => r()));
    await new Promise(r => this.server.close(() => r()));
    try { fs.unlinkSync(this.socketPath); } catch { /* gone */ }
  }

  dropClient() { if (this.client) this.client.terminate(); }

  emit(sessionId, method, params) {
    if (!this.client) return;
    const msg = { method, params };
    if (sessionId) msg.sessionId = sessionId;
    this.client.send(JSON.stringify(msg));
  }

  _reply(id, sessionId, result, error) {
    if (!this.client) return;
    const msg = { id };
    if (sessionId) msg.sessionId = sessionId;
    if (error) msg.error = { code: error.code || -32000, message: error.message };
    else msg.result = result || {};
    this.client.send(JSON.stringify(msg));
  }

  _onMessage(text) {
    const msg = JSON.parse(text);
    const sessionId = msg.sessionId || '';
    this.log.push({ sessionId, method: msg.method, params: msg.params || {}, raw: text });
    const session = sessionId ? this.sessions.get(sessionId) : this.root;
    if (!session) { this._reply(msg.id, sessionId, null, new CdpError(`Session with given id not found.`)); return; }
    const target = this.targets.get(session.targetId);
    if (target && target.blocked && /^(Runtime|Page|DOM|Input|Emulation|Network|Log)\./.test(msg.method)) return;   // a renderer stuck in a dialog
    if (target && target.crashed) {         // no renderer: only Chromium itself answers
      if (msg.method === 'Inspector.enable') this.emit(sessionId, 'Inspector.targetCrashed', {});
      else if (msg.method === 'Page.navigate') target.crashed = !!target.crashesAgain;
      else if (msg.method === 'Page.getNavigationHistory') {
        if (target.crashed === 'silent') return;
        this._reply(msg.id, sessionId, { currentIndex: 1, entries: [{ id: 4, url: 'about:blank' }, { id: 5, url: target.url }] });
        return;
      } else if (msg.method === 'Page.navigateToHistoryEntry') {     // loads a restored tab, does nothing for a killed one
        if (target.crashed === 'unloaded') { target.crashed = false; this.emit(sessionId, 'Page.frameStartedNavigating', {}); }
      }
      else if (/^(Runtime|Page|DOM|Input|Emulation|Network|Log)\./.test(msg.method)) return;
    }
    let result;
    try {
      const hook = this.hooks[msg.method];
      result = hook ? hook(msg.params || {}, { session, target, fake: this }) : undefined;
      if (result === undefined) result = this._handle(msg.method, msg.params || {}, session, target);
    } catch (e) {
      this._reply(msg.id, sessionId, null, e);
      return;
    }
    if (result && result.__noReply) return;
    this._reply(msg.id, sessionId, result);
    if (this.after) this.after(msg, session);
  }

  // ---- sessions ------------------------------------------------------------------------------

  _allSessions() { return [this.root, ...this.sessions.values()]; }

  _newSession(parent, targetId) {
    const s = { id: crypto.randomBytes(16).toString('hex').toUpperCase(), targetId, parent, autoAttach: null, discover: false, downloads: null, autoChildren: new Set() };
    this.sessions.set(s.id, s);
    return s;
  }

  _autoAttach(parent, target) {
    const child = this._newSession(parent, target.targetId);
    parent.autoChildren.add(child.id);
    this.emit(parent.id, 'Target.attachedToTarget', { sessionId: child.id, targetInfo: this.info(target), waitingForDebugger: !!(parent.autoAttach && parent.autoAttach.waitForDebuggerOnStart) });
    return child;
  }

  _detach(s) {
    for (const c of [...this.sessions.values()]) if (c.parent === s) this._detach(c);
    if (!this.sessions.has(s.id)) return;
    this.sessions.delete(s.id);
    if (s.parent) s.parent.autoChildren.delete(s.id);
    this.emit(s.parent ? s.parent.id : '', 'Target.detachedFromTarget', { sessionId: s.id, targetId: s.targetId });
  }

  sessionsFor(targetId) { return [...this.sessions.values()].filter(s => s.targetId === targetId); }

  // A document response (Network.responseReceived, type Document unless given) for a frame of `targetId`, sent to the
  // sessions on that target that enabled Network and that Chromium did not attach on its own (Playwright's are
  // auto-attached): the engine's watchers. Returns how many sessions got it.
  // `url` and `securityState` default to a plain http document; an https one Chromium loaded although its certificate
  // has an error says securityState 'insecure'.
  documentResponse(targetId, { frameId, loaderId, remoteIPAddress, type = 'Document', url = 'http://fake.invalid/', securityState }) {
    const to = this.sessionsFor(targetId).filter(s => s.network && !(s.parent && s.parent.autoChildren.has(s.id)));
    for (const s of to) {
      this.emit(s.id, 'Network.responseReceived', { requestId: loaderId, loaderId, frameId, type, timestamp: 1,
        response: { url, status: 200, statusText: 'OK', headers: {}, mimeType: 'text/html',
          ...(remoteIPAddress === undefined ? {} : { remoteIPAddress }), remotePort: 80,
          ...(securityState === undefined ? {} : { securityState }) } });
    }
    return to.length;
  }

  // A main-frame navigation of `targetId` (Page.frameNavigated) to the engine's watchers (sessions that enabled Page and
  // that Chromium did not attach on its own). The frame becomes the target's main frame.
  frameNavigated(targetId, frame) {
    const t = this.targets.get(targetId);
    const main = { id: targetId, loaderId: 'LOADER-' + this.nextId++, securityOrigin: '://', ...frame };
    t.frames = [main, ...t.frames.filter(f => f.parentId)];
    t.url = main.url;
    const to = this.sessionsFor(targetId).filter(s => s.page && !(s.parent && s.parent.autoChildren.has(s.id)));
    for (const s of to) this.emit(s.id, 'Page.frameNavigated', { frame: { ...main, mimeType: 'text/html' }, type: 'Navigation' });
    return to.length;
  }

  // ---- CDP -----------------------------------------------------------------------------------

  _object(o) { const id = `obj-${this.nextId++}`; this.objects.set(id, o); return id; }

  _handle(method, p, session, target) {
    switch (method) {
      case 'Browser.getVersion':
        return { protocolVersion: '1.3', product: 'Chrome/154.0.8037.97', revision: '@fake', jsVersion: '15.4',
          userAgent: 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/154.0.0.0 Safari/537.36' };
      case 'Browser.setDownloadBehavior':
        session.downloads = { behavior: p.behavior, eventsEnabled: !!p.eventsEnabled };
        return {};
      case 'Target.getBrowserContexts':
        return { browserContextIds: [], defaultBrowserContextId: DEFAULT_CONTEXT };
      case 'Target.createBrowserContext':
        return { browserContextId: 'CTX-' + this.nextId++ };
      case 'Target.disposeBrowserContext':
        return {};
      case 'Target.getTargetInfo': {
        if (!p.targetId) return { targetInfo: { targetId: session === this.root || !target ? BROWSER_TARGET : target.targetId, type: 'browser', title: '', url: '', attached: true, canAccessOpener: false } };
        const t = this.targets.get(p.targetId);
        if (!t) throw new CdpError('No target with given id found', -32602);
        return { targetInfo: this.info(t) };
      }
      case 'Target.getTargets':
        return { targetInfos: [...this.targets.values()].filter(t => defaultFilterMatch(t.type, p.filter)).map(t => this.info(t)) };
      case 'Target.setDiscoverTargets':
        session.discover = !!p.discover;
        if (p.discover) for (const t of this.targets.values()) this.emit(session.id, 'Target.targetCreated', { targetInfo: this.info(t) });
        return {};
      case 'Target.setAutoAttach': {
        if (!p.autoAttach) {
          session.autoAttach = null;
          for (const id of [...session.autoChildren]) { const c = this.sessions.get(id); if (c) this._detach(c); }
          return {};
        }
        const already = new Set([...session.autoChildren].map(id => this.sessions.get(id)).filter(Boolean).map(c => c.targetId));
        session.autoAttach = { waitForDebuggerOnStart: !!p.waitForDebuggerOnStart, filter: p.filter };
        if (session.targetId === BROWSER_TARGET) {
          for (const t of this.targets.values()) if (!already.has(t.targetId) && defaultFilterMatch(t.type, p.filter)) this._autoAttach(session, t);
        } else if (target && target.type === 'tab') {
          const page = this.targets.get(target.pageTargetId);
          if (page && !already.has(page.targetId)) this._autoAttach(session, page);
        }
        return {};
      }
      case 'Target.attachToBrowserTarget':
        return { sessionId: this._newSession(session, BROWSER_TARGET).id };
      case 'Target.attachToTarget': {
        const t = this.targets.get(p.targetId);
        if (!t) throw new CdpError('No target with given id found', -32602);
        const s = this._newSession(session, t.targetId);
        this.emit(session.id, 'Target.attachedToTarget', { sessionId: s.id, targetInfo: this.info(t), waitingForDebugger: false });
        return { sessionId: s.id };
      }
      case 'Target.detachFromTarget': {
        let s = p.sessionId ? this.sessions.get(p.sessionId) : [...this.sessions.values()].find(x => x.parent === session && x.targetId === p.targetId);
        if (!s || s.parent !== session) throw new CdpError('No session with given id');
        this._detach(s);
        return {};
      }
      case 'Target.createTarget': {
        const id = crypto.randomBytes(16).toString('hex').toUpperCase();
        this.addTarget({ targetId: id, url: p.url || 'about:blank', title: '' });
        return { targetId: id };
      }
      case 'Target.closeTarget':
        this.removeTarget(p.targetId);
        return { success: true };
      case 'Extensions.loadUnpacked': {
        const id = crypto.createHash('sha256').update(p.path).digest('hex').slice(0, 32).replace(/[0-9a-f]/g, c => 'abcdefghijklmnop'[parseInt(c, 16)]);
        this.extensions.set(id, { id, name: 'Fake extension', version: '1.0.0', path: p.path, enabled: true });
        return { id };
      }
      case 'Extensions.getExtensions':
        return { extensions: [...this.extensions.values()] };
      case 'Extensions.uninstall':
        if (!this.extensions.delete(p.id)) throw new CdpError('Extension not found');
        return {};
      case 'Extensions.triggerAction': {
        const t = this.targets.get(p.targetId);
        if (!t || t.type !== 'tab') throw new CdpError('Action can only be triggered on a tab target.');
        return {};
      }
      case 'Page.getFrameTree': {
        if (!target) throw new CdpError(`'Page.getFrameTree' wasn't found`, -32601);
        const build = f => ({ frame: { ...f, mimeType: 'text/html' }, childFrames: target.frames.filter(c => c.parentId === f.id).map(build) });
        return { frameTree: build(target.frames.find(f => !f.parentId)) };
      }
      case 'Page.addScriptToEvaluateOnNewDocument':
        return { identifier: String(this.nextId++) };
      case 'Network.enable':
        session.network = { ...p };
        return {};
      case 'Page.enable':
        session.page = true;
        return {};
      case 'Runtime.enable':
        session.runtime = true;
        for (const f of (target && target.frames) || []) {
          const id = this.nextId++;
          const context = { id, uniqueId: `${target.targetId}:${f.loaderId}:${id}`, auxData: { frameId: f.id, isDefault: true } };
          this.contexts.set(id, { sessionId: session.id, targetId: target.targetId, frameId: f.id, ...context });
          this.emit(session.id, 'Runtime.executionContextCreated', { context });
        }
        return {};
      // A tab's certificate state (target.security: a VisibleSecurityState) once Security.enable runs, and the
      // certificates Chromium holds per origin (target.certificates: origin -> [DER as base64]).
      case 'Security.enable':
        this.emit(session.id, 'Security.visibleSecurityStateChanged', { visibleSecurityState: (target && target.security) || { securityState: 'neutral', securityStateIssueIds: [] } });
        return {};
      case 'Network.getCertificate':
        return { tableNames: ((target && target.certificates) || {})[p.origin] || [] };
      case 'Page.createIsolatedWorld': {
        if (!this.frame(target.targetId, p.frameId)) throw new CdpError('No frame for given id found');
        const id = this.nextId++;
        this.contexts.set(id, { sessionId: session.id, targetId: target.targetId, frameId: p.frameId });
        return { executionContextId: id };
      }
      case 'Page.handleJavaScriptDialog':
        if (!target.dialog) throw new CdpError('No dialog is showing');
        target.dialog = null;
        for (const s of this.sessionsFor(target.targetId)) this.emit(s.id, 'Page.javascriptDialogClosed', { result: !!p.accept, userInput: p.promptText || '' });
        return {};
      case 'DOM.resolveNode': {
        const node = target && target.nodes.get(p.backendNodeId);
        if (!node) throw new CdpError('No node with given id found');
        const ctx = p.executionContextId ? this.contexts.get(p.executionContextId) : null;
        if (p.executionContextId && (!ctx || ctx.targetId !== target.targetId)) throw new CdpError('Cannot find context with specified id');
        return { object: { type: 'object', subtype: 'node', className: 'HTMLElement', objectId: this._object({ kind: 'node', targetId: target.targetId, node, frameId: ctx ? ctx.frameId : node.frameId, world: ctx ? 'isolated' : 'main' }) } };
      }
      case 'DOM.describeNode': {
        let node;
        if (p.objectId) { const o = this.objects.get(p.objectId); node = o && o.node; } else node = target && target.nodes.get(p.backendNodeId);
        if (!node) throw new CdpError('No node with given id found');
        return { node: { nodeId: 0, backendNodeId: node.backendNodeId, nodeType: 1, nodeName: node.nodeName, localName: node.nodeName.toLowerCase(), nodeValue: '', attributes: node.attributes || [] } };
      }
      case 'DOM.focus': {
        const node = target.nodes.get(p.backendNodeId);
        if (!node) throw new CdpError('No node with given id found');
        target.focused = node.state.unfocusable ? null : node.backendNodeId;
        return {};
      }
      case 'Input.insertText': {
        const node = target.nodes.get(target.focused);
        // select() before the insert replaces what the field held, as in a real input.
        if (node && !node.state.dropsInput) node.value = node.selectAll ? p.text : node.value + p.text;
        // A field that takes fewer characters than inserted (maxlength) keeps the start of the text.
        if (node && Number.isInteger(node.state.truncateTo)) node.value = node.value.slice(0, node.state.truncateTo);
        if (node) node.selectAll = false;
        return {};
      }
      case 'Input.dispatchKeyEvent':
        if (p.type === 'keyDown' && p.key === 'Enter')
          target.submitted = (target.submitted || []).concat([{ method: 'enter', focused: this._focusedAnywhere(target) }]);
        return {};
      case 'Runtime.callFunctionOn':
        return this._callFunction(p, session, target);
      case 'Runtime.getProperties': {
        const o = this.objects.get(p.objectId);
        if (!o || o.kind !== 'list') return { result: [] };
        return { result: o.nodes.map((node, i) => ({ name: String(i), configurable: true, enumerable: true, isOwn: true,
          value: { type: 'object', subtype: 'node', objectId: this._object({ kind: 'node', targetId: o.targetId, node, frameId: o.frameId, world: 'isolated' }) } })) };
      }
      case 'Runtime.evaluate': {
        if (p.uniqueContextId && ![...this.contexts.values()].some(c => c.sessionId === session.id && c.uniqueId === p.uniqueContextId))
          throw new CdpError('Cannot find context with specified unique id');
        // A certificate interstitial answers what it says of itself (target.interstitial) and records a proceed.
        const marker = (/\/\*ce:(\w+)\*\//.exec(p.expression || '') || [])[1];
        if (marker === 'interstitial') return { result: { type: 'object', value: (target && target.interstitial) || { overridable: false, controller: false } } };
        if (marker === 'proceed') {
          target.proceeded = (target.proceeded || 0) + 1;
          return { result: { type: 'undefined' } };
        }
        return { result: { type: 'number', value: 0, description: '0' } };
      }
      case 'DOMDebugger.getEventListeners': {
        // As Chromium: the listeners of the world the object was resolved in (the page's are its main world's).
        const o = this.objects.get(p.objectId);
        const types = o && o.node && o.world === 'main' ? (o.node.listeners || []) : [];
        return { listeners: types.map(type => ({ type, useCapture: false, passive: false, once: false, scriptId: '1',
          lineNumber: 0, columnNumber: 0 })) };
      }
      default:
        return {};
    }
  }

  _callFunction(p, session, target) {
    const fn = p.functionDeclaration || '';
    const marker = (/\/\*ce:(\w+)\*\//.exec(fn) || [])[1];
    const o = p.objectId ? this.objects.get(p.objectId) : null;
    const value = v => ({ result: { type: typeof v === 'object' ? 'object' : typeof v, value: v } });
    switch (marker) {
      case 'collect': {
        const ctx = this.contexts.get(p.executionContextId);
        const nodes = [...target.nodes.values()].filter(n => n.frameId === ctx.frameId && n.nodeName === 'INPUT');
        return { result: { type: 'object', subtype: 'array', objectId: this._object({ kind: 'list', targetId: target.targetId, frameId: ctx.frameId, nodes }) } };
      }
      case 'describe':
        return value(o.nodes.map(n => ({ type: n.state.type || 'text', visible: n.state.visible,
          transparentOtp: n.state.transparentOtp === true, dialog: n.state.dialog === true, dialogIndex: n.state.dialogIndex ?? -1, dialogCode: n.state.dialogCode === true, disabled: n.state.disabled, readOnly: n.state.readOnly,
          form: n.state.form ?? 0, maxLength: n.state.maxLength ?? -1, method: n.state.method ?? null,
          target: n.state.target ?? null })));
      case 'typed': {
        // The password fields of that frame that hold a value: only a boolean leaves the page.
        const ctx = this.contexts.get(p.executionContextId);
        const attr = (n, k) => { const a = n.attributes || []; const i = a.indexOf(k); return i >= 0 && i % 2 === 0 ? String(a[i + 1]) : ''; };
        const text = n => ['text', 'search', 'tel', 'email', 'url'].includes(n.state.type || 'text');
        const surely = n => (n.state.type || 'text') === 'password'
          || (text(n) && (/\b(current|new)-password\b/i.test(attr(n, 'autocomplete')) || n.state.masked === true));
        const secret = n => surely(n) || (text(n) && /pass|pwd|secret|(^|[^a-z])pw([^a-z]|$)/i.test(attr(n, 'name') + ' ' + attr(n, 'id')));
        const filled = (test) => [...target.nodes.values()].filter(n => n.frameId === ctx.frameId && n.nodeName === 'INPUT'
          && n.value !== '' && test(n));
        return value(filled(secret).length > 0);
      }
      case 'signals': {
        const ctx = this.contexts.get(p.executionContextId);
        const sig = (target.signals || {})[ctx.frameId] || {};
        return value({ error_count: 0, captcha: false, passkey: false, device_approval: false, signed_in: false, ready: true, ...sig });
      }
      case 'focused':
        return value({ focused: target.focused === o.node.backendNodeId, visible: !target.background });
      case 'ancestors': {
        // The field's form and its ancestors as one FORM node: state.submitListener, a page's submit handler there.
        const id = 900000 + o.node.backendNodeId;
        const form = { backendNodeId: id, nodeName: 'FORM', frameId: o.node.frameId, state: {}, attributes: [],
          listeners: o.node.state.submitListener ? ['submit'] : [] };
        target.nodes.set(id, form);
        return { result: { type: 'object', subtype: 'array', objectId: this._object({ kind: 'list', targetId: target.targetId,
          frameId: o.node.frameId, nodes: [form], world: 'isolated' }) } };
      }
      case 'guard':
        target.guarded = (target.guarded || []).concat([o.node.backendNodeId]);
        return value(true);
      case 'stopped':
        return value(o.node.state.getStopped === true);
      case 'activate': {
        const form = o.node.state.form ?? 0;
        if (form < 0) return value({ done: false, why: 'no_form' });
        const control = [...target.nodes.values()].find(n => n.state.submit && (n.state.form ?? 0) === form && n.frameId === o.node.frameId);
        if (!control) return value({ done: false, why: 'no_submit_control' });
        target.submitted = (target.submitted || []).concat([{ method: 'control', node: o.node.backendNodeId }]);
        return value({ done: true });
      }
      case 'clear':
        if (!o.node.state.keepsValue) o.node.value = '';
        return value({ empty: o.node.value.length === 0 });
      case 'state': {
        const n = o.node;
        return value({ connected: n.state.connected, sameDocument: n.frameId === o.frameId, tag: n.nodeName,
          type: n.nodeName === 'INPUT' ? (n.state.type || 'text') : null, disabled: n.state.disabled, readOnly: n.state.readOnly, visible: n.state.visible });
      }
      case 'select':
        o.node.selectAll = true;
        return value({ focused: target.focused === o.node.backendNodeId });
      case 'verify':
        return value({ focused: target.focused === o.node.backendNodeId, lengthMatches: o.node.value.length === p.arguments[0].value });
      default:
        return value(undefined);
    }
  }

  // ---- scripted browser behaviour ------------------------------------------------------------

  download(method, params) {
    for (const s of this._allSessions()) if (s.downloads && s.downloads.eventsEnabled) this.emit(s.id, method, params);
  }

  openDialog(targetId, type, message, defaultPrompt = '') {
    const t = this.targets.get(targetId);
    t.dialog = { type, message };
    for (const s of this.sessionsFor(targetId))
      this.emit(s.id, 'Page.javascriptDialogOpening', { url: t.url, frameId: targetId, message, type, hasBrowserHandler: true, defaultPrompt });
  }

  sent(method) { return this.log.filter(m => m.method === method); }

  // The focused input of a page or of one of its out-of-process frames (keyboard input follows focus).
  _focusedAnywhere(page) {
    if (page.focused) return page.focused;
    for (const t of this.targets.values()) if (t.type === 'iframe' && t.focused) return t.focused;
    return null;
  }
}

module.exports = { FakeBrowser, DEFAULT_CONTEXT, BROWSER_TARGET, CdpError };
