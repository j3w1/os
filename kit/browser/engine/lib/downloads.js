'use strict';
// Download bookkeeping from Browser.downloadWillBegin / Browser.downloadProgress, which the engine
// receives because its control session set Browser.setDownloadBehavior {behavior:'default',
// eventsEnabled:true}: Chromium keeps saving into the profile's own download folder.
//
// After a (re)connect the engine knows nothing about downloads that began earlier; the files tell:
// a .crdownload in the download folder is a download in progress or one that was interrupted.

const fs = require('node:fs');
const path = require('node:path');

const STATE = { inProgress: 'in_progress', completed: 'completed', canceled: 'canceled' };
const PROGRESS_EVENT_MS = 1000;

class Downloads {
  constructor({ dir, emit }) {
    this.dir = dir;
    this.emit = emit;
    this.items = new Map();
  }

  _publish(item, force) {
    const now = Date.now();
    if (!force && now - item._lastEvent < PROGRESS_EVENT_MS) return;
    item._lastEvent = now;
    this.emit(this._view(item));
  }

  _view(item) {
    const { _lastEvent, ...rest } = item;
    return rest;
  }

  willBegin(p) {
    const item = {
      guid: p.guid, url: p.url || null, suggested_filename: p.suggestedFilename || null,
      state: 'in_progress', received_bytes: 0, total_bytes: 0, file_path: null,
      source: 'cdp', started_at: new Date().toISOString(), _lastEvent: 0,
    };
    if (typeof p.frameId === 'string' && p.frameId) item.frame_id = p.frameId;
    this.items.set(p.guid, item);
    this._publish(item, true);
  }

  progress(p) {
    let item = this.items.get(p.guid);
    if (!item) {
      // Began before this engine connected and is still reporting.
      item = { guid: p.guid, url: null, suggested_filename: null, state: 'in_progress', received_bytes: 0,
        total_bytes: 0, file_path: null, source: 'cdp', started_at: null, _lastEvent: 0 };
      this.items.set(p.guid, item);
    }
    const state = STATE[p.state] || p.state;
    const changed = state !== item.state;
    item.state = state;
    if (typeof p.receivedBytes === 'number') item.received_bytes = p.receivedBytes;
    if (typeof p.totalBytes === 'number') item.total_bytes = p.totalBytes;
    if (p.filePath) item.file_path = p.filePath;
    this._publish(item, changed);
  }

  reconcile() {
    let names = [];
    try { names = fs.readdirSync(this.dir); } catch { return null; }
    let found = 0;
    for (const name of names) {
      if (!name.endsWith('.crdownload')) continue;
      const file = path.join(this.dir, name);
      let size = 0;
      try {
        size = fs.statSync(file).size;
      } catch (err) {
        if (err.code === 'ENOENT') continue;
        return null;
      }
      const guid = `file:${name}`;
      if (this.items.get(guid)?.state === 'in_progress_or_interrupted') continue;
      this.items.set(guid, { guid, url: null, suggested_filename: null, state: 'in_progress_or_interrupted',
        received_bytes: size, total_bytes: 0, file_path: file, source: 'reconciled', started_at: null, _lastEvent: 0 });
      found++;
    }
    return found;
  }

  // A missing partial could have been renamed or removed. It says nothing about a CDP GUID.
  list() {
    const reconciled = this.reconcile();
    for (const item of this.items.values()) {
      if (item.source !== 'reconciled' || item.state !== 'in_progress_or_interrupted') continue;
      try {
        item.received_bytes = fs.statSync(item.file_path).size;
      } catch (err) {
        if (err.code === 'ENOENT') {
          item.state = 'ended_unknown';
          this._publish(item, true);
        }
      }
    }
    return { downloads: [...this.items.values()].map(i => this._view(i)), reconciled_downloads: reconciled };
  }
}

module.exports = { Downloads };
