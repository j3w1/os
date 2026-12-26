'use strict';
// Extension development through the experimental CDP Extensions domain (Chromium 154: works on the
// pipe without extra flags). Loads are session-scoped: they are gone after a browser restart, and
// the controller re-applies its registry; this module only reports what is loaded.
//
// Service-worker logs: a dedicated browser session auto-attaches to service workers with
// waitForDebuggerOnStart, enables Runtime and Log, and only then lets the worker run, so the first
// instruction's output is captured. Runtime.enable also replays what a worker that was already
// running logged earlier. Entries are kept in a bounded ring per extension id.

const fs = require('node:fs');
const path = require('node:path');
const { refused, invalid } = require('./rpc');

const RING = 1000;
const TEXT_MAX = 8192;

function extensionIdOf(url) {
  const m = /^chrome-extension:\/\/([a-p]{32})\//.exec(url || '');
  return m ? m[1] : null;
}

function remoteText(arg) {
  if (!arg) return '';
  if (arg.value !== undefined) return typeof arg.value === 'string' ? arg.value : JSON.stringify(arg.value);
  if (arg.unserializableValue !== undefined) return arg.unserializableValue;
  return arg.description || arg.type || '';
}

class Extensions {
  constructor({ control, isTarget, resolveTab, diag }) {
    this.control = control;
    this.isTarget = isTarget;
    this.resolveTab = resolveTab;
    this.diag = diag;
    this.rings = new Map();
    this.seq = 0;
    this.workers = new Map();   // sessionId -> { extId, targetId, session }
  }

  _ring(extId) {
    let r = this.rings.get(extId);
    if (!r) { r = { entries: [], dropped: 0 }; this.rings.set(extId, r); }
    return r;
  }

  _push(extId, entry) {
    const r = this._ring(extId);
    entry.seq = ++this.seq;
    entry.ts = new Date().toISOString();
    if (typeof entry.text === 'string' && entry.text.length > TEXT_MAX) entry.text = entry.text.slice(0, TEXT_MAX) + '…';
    r.entries.push(entry);
    if (r.entries.length > RING) { r.entries.shift(); r.dropped++; }
  }

  // The service-worker capture session; called once at init.
  async startCapture(swSession) {
    this.sw = swSession;
    swSession.on('Target.attachedToTarget', p => this._attached(p).catch(e => this.diag(`sw attach: ${e && e.message}`)));
    swSession.on('Target.detachedFromTarget', p => {
      const w = this.workers.get(p.sessionId);
      if (!w) return;
      this.workers.delete(p.sessionId);
      this._push(w.extId, { kind: 'lifecycle', level: 'info', text: 'service worker stopped or detached', worker_target_id: w.targetId });
    });
    await swSession.send('Target.setAutoAttach', {
      autoAttach: true, waitForDebuggerOnStart: true, flatten: true,
      filter: [{ type: 'service_worker', exclude: false }, { exclude: true }],
    });
  }

  async _attached({ sessionId, targetInfo, waitingForDebugger }) {
    const child = this.sw.adoptChild(sessionId, targetInfo.targetId, 'service-worker');
    const extId = extensionIdOf(targetInfo.url);
    if (!extId) {
      // Not an extension's worker: let it run and let go of it.
      await child.send('Runtime.runIfWaitingForDebugger').catch(() => {});
      await child.detach();
      return;
    }
    this.workers.set(sessionId, { extId, targetId: targetInfo.targetId, session: child });
    this._push(extId, { kind: 'lifecycle', level: 'info', text: `service worker attached${waitingForDebugger ? ' before its first instruction' : ' while running'}`, url: targetInfo.url, worker_target_id: targetInfo.targetId });
    child.on('Runtime.consoleAPICalled', p => {
      const top = (p.stackTrace && p.stackTrace.callFrames && p.stackTrace.callFrames[0]) || {};
      this._push(extId, { kind: 'console', level: p.type, text: (p.args || []).map(remoteText).join(' '), url: top.url || null,
        line: top.lineNumber ?? null, column: top.columnNumber ?? null, worker_target_id: targetInfo.targetId });
    });
    child.on('Runtime.exceptionThrown', p => {
      const d = p.exceptionDetails || {};
      this._push(extId, { kind: 'exception', level: 'error', text: (d.exception && d.exception.description) || d.text || 'exception',
        url: d.url || null, line: d.lineNumber ?? null, column: d.columnNumber ?? null, worker_target_id: targetInfo.targetId });
    });
    child.on('Log.entryAdded', p => {
      const e = p.entry || {};
      this._push(extId, { kind: 'log', level: e.level, text: e.text, url: e.url || null, line: e.lineNumber ?? null, column: null, worker_target_id: targetInfo.targetId });
    });
    await child.send('Runtime.enable');
    await child.send('Log.enable').catch(() => {});
    await child.send('Runtime.runIfWaitingForDebugger');
  }

  async list() {
    const { extensions } = await this.control.send('Extensions.getExtensions');
    return { extensions: (extensions || []).map(e => ({ id: e.id, name: e.name, version: e.version, path: e.path, enabled: e.enabled })) };
  }

  _checkPath(p) {
    if (typeof p !== 'string' || !path.isAbsolute(p)) throw invalid('path must be an absolute folder path');
    if (!fs.existsSync(path.join(p, 'manifest.json'))) throw refused('no_manifest', 'no manifest.json in that folder');
    return p;
  }

  async load({ path: p }) {
    const { id } = await this.control.send('Extensions.loadUnpacked', { path: this._checkPath(p) });
    return { id };
  }

  async reload({ id, path: p }) {
    let folder = p;
    if (!folder) {
      if (typeof id !== 'string') throw invalid('id or path is required');
      const found = (await this.list()).extensions.find(e => e.id === id);
      if (!found || !found.path) throw refused('not_loaded', 'that extension is not loaded unpacked');
      folder = found.path;
    }
    const { id: newId } = await this.control.send('Extensions.loadUnpacked', { path: this._checkPath(folder) });
    return { id: newId };
  }

  async uninstall({ id }) {
    if (typeof id !== 'string' || !id) throw invalid('id is required');
    await this.control.send('Extensions.uninstall', { id });
    return { uninstalled: true };
  }

  async triggerAction({ id, tab_target_id: tabTargetId }) {
    if (typeof id !== 'string' || typeof tabTargetId !== 'string') throw invalid('id and tab_target_id are required');
    const tab = await this.resolveTab(tabTargetId);
    if (!tab) throw refused('target_gone');
    await this.control.send('Extensions.triggerAction', { id, targetId: tab });
    return { triggered: true, tab_target_id: tab };
  }

  swLogs({ id, since, limit }) {
    if (typeof id !== 'string' || !id) throw invalid('id is required');
    const after = Number.isInteger(since) ? since : 0;
    const max = Number.isInteger(limit) && limit > 0 ? Math.min(limit, RING) : RING;
    const r = this.rings.get(id) || { entries: [], dropped: 0 };
    const entries = r.entries.filter(e => e.seq > after).slice(0, max);
    const running = [...this.workers.values()].filter(w => w.extId === id).map(w => w.targetId);
    return { id, entries, next_seq: entries.length ? entries[entries.length - 1].seq : after, dropped: r.dropped, running_workers: running };
  }
}

module.exports = { Extensions, extensionIdOf };
