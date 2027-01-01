'use strict';
// Mocked: download bookkeeping from CDP events and reconciliation with the download folder.

const { describe, test, before, after } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { Downloads } = require('../lib/downloads');
const { EngineProcess, initParams, startWorld, until } = require('./support/harness');
const { DEFAULT_CONTEXT } = require('./support/fake-cdp');

test('partial reconciliation reports unreadable scans and only ends rows on ENOENT', t => {
  const dir = '/fixture/downloads';
  const emitted = [];
  const downloads = new Downloads({ dir, emit: row => emitted.push(row) });
  let names = ['saved-name.crdownload'];
  let scanError;
  let statError;
  t.mock.method(fs, 'readdirSync', () => {
    if (scanError) throw Object.assign(new Error(scanError), { code: scanError });
    return names;
  });
  t.mock.method(fs, 'statSync', file => {
    if (statError) throw Object.assign(new Error(statError), { code: statError });
    if (!names.includes(path.basename(file))) throw Object.assign(new Error('missing'), { code: 'ENOENT' });
    return { size: 12 };
  });

  assert.equal(downloads.reconcile(), 1);
  scanError = 'EIO';
  assert.equal(downloads.reconcile(), null);
  scanError = undefined;
  statError = 'EIO';
  assert.equal(downloads.reconcile(), null);
  assert.equal(downloads.list().downloads[0].state, 'in_progress_or_interrupted');
  assert.deepEqual(emitted, []);

  names = ['renamed.crdownload'];
  statError = undefined;
  assert.deepEqual(downloads.list().downloads.map(row => [row.guid, row.state]), [
    ['file:saved-name.crdownload', 'ended_unknown'],
    ['file:renamed.crdownload', 'in_progress_or_interrupted'],
  ]);
});

describe('downloads', () => {
  let w;
  before(async () => {
    w = await startWorld({
      before: ({ dir }) => {
        fs.writeFileSync(path.join(dir, 'downloads', 'Unconfirmed 4242.crdownload'), '12345');
        fs.writeFileSync(path.join(dir, 'downloads', 'finished.txt'), 'done');
      },
    });
  });
  after(async () => { await w.close(); });

  const list = async () => (await w.engine.call('downloads.list')).downloads;

  test('a .crdownload found at connect is reported as in progress or interrupted', async () => {
    assert.equal(w.initResult.reconciled_downloads, 1);
    const [item] = await list();
    assert.deepEqual({ ...item }, {
      guid: 'file:Unconfirmed 4242.crdownload', url: null, suggested_filename: null, state: 'in_progress_or_interrupted',
      received_bytes: 5, total_bytes: 0, file_path: path.join(w.dir, 'downloads', 'Unconfirmed 4242.crdownload'), source: 'reconciled', started_at: null,
    });
  });

  test('CDP progress becomes downloads.list entries and event.download', async () => {
    w.fake.download('Browser.downloadWillBegin', { frameId: 'PAGE0000000000000000000000000001', guid: 'g-1', url: 'http://127.0.0.1:9/dl.txt', suggestedFilename: 'dl.txt' });
    const begun = await w.engine.waitEvent('event.download', p => p.guid === 'g-1' && p.state === 'in_progress');
    assert.equal(begun.params.suggested_filename, 'dl.txt');
    w.fake.download('Browser.downloadProgress', { guid: 'g-1', totalBytes: 10, receivedBytes: 4, state: 'inProgress' });
    w.fake.download('Browser.downloadProgress', { guid: 'g-1', totalBytes: 10, receivedBytes: 10, state: 'completed', filePath: '/home/owner/Downloads/dl.txt' });
    const done = await w.engine.waitEvent('event.download', p => p.guid === 'g-1' && p.state === 'completed');
    assert.equal(done.params.file_path, '/home/owner/Downloads/dl.txt');
    assert.equal(done.params.received_bytes, 10);
    const item = (await list()).find(d => d.guid === 'g-1');
    assert.equal(item.state, 'completed');
    assert.equal(item.total_bytes, 10);
  });

  test('concurrent same-name Blob downloads keep their own observed CDP frames', async () => {
    const sameName = 'download-fixture.xlsx';
    const expected = [['export-a', 'frame-a'], ['export-b', 'frame-b']];
    for (const [guid, frameId] of expected) {
      w.fake.download('Browser.downloadWillBegin', { guid, frameId, suggestedFilename: sameName,
        url: 'blob:chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/' + guid });
    }
    for (const [guid, frameId] of [...expected].reverse()) {
      w.fake.download('Browser.downloadProgress', { guid, receivedBytes: 10, totalBytes: 10, state: 'completed' });
      const done = await w.engine.waitEvent('event.download', p => p.guid === guid && p.state === 'completed');
      assert.equal(done.params.frame_id, frameId);
    }
    const rows = (await list()).filter(row => row.suggested_filename === sameName);
    assert.deepEqual(rows.map(row => [row.guid, row.frame_id]), expected);
    assert.ok(rows.every(row => row.target_id === undefined));
  });

  test('missing start observations and progress fields supply no frame', async () => {
    for (const [guid, frameId] of [['no-start', undefined], ['missing-frame', '']]) {
      if (guid === 'missing-frame') w.fake.download('Browser.downloadWillBegin', { guid, frameId });
      w.fake.download('Browser.downloadProgress', { guid, state: 'completed', frameId: 'ignored-progress-frame' });
      const done = await w.engine.waitEvent('event.download', p => p.guid === guid && p.state === 'completed');
      assert.equal(done.params.frame_id, undefined);
    }
  });

  test('cancellation and downloads that began before the engine connected', async () => {
    w.fake.download('Browser.downloadProgress', { guid: 'g-early', totalBytes: 100, receivedBytes: 50, state: 'inProgress' });
    await until(async () => (await list()).some(d => d.guid === 'g-early'), 3000, 'early download listed');
    w.fake.download('Browser.downloadProgress', { guid: 'g-early', totalBytes: 100, receivedBytes: 50, state: 'canceled' });
    await w.engine.waitEvent('event.download', p => p.guid === 'g-early' && p.state === 'canceled');
  });

  test('a reconciled partial file that disappears is reported as ended, outcome unknown', async () => {
    fs.rmSync(path.join(w.dir, 'downloads', 'Unconfirmed 4242.crdownload'));
    const item = (await list()).find(d => d.source === 'reconciled');
    assert.equal(item.state, 'ended_unknown');
    await w.engine.waitEvent('event.download', p => p.guid === 'file:Unconfirmed 4242.crdownload' && p.state === 'ended_unknown');
  });

  test('the engine never redirected or overrode default-context downloads', () => {
    for (const m of w.fake.sent('Browser.setDownloadBehavior')) {
      assert.equal(m.params.behavior, 'deny');
      assert.ok(m.params.browserContextId && m.params.browserContextId !== DEFAULT_CONTEXT);
    }
    assert.equal(w.fake.sent('Page.setDownloadBehavior').length, 0);
  });
});

test('a replacement engine never recovers a frame from a partial file or later progress', async () => {
  const w = await startWorld();
  const guid = 'earlier-download';
  let replacement;
  try {
    w.fake.download('Browser.downloadWillBegin', { guid, frameId: 'original-frame', suggestedFilename: 'fixture.xlsx' });
    const original = await w.engine.waitEvent('event.download', p => p.guid === guid);
    assert.equal(original.params.frame_id, 'original-frame');
    fs.writeFileSync(path.join(w.dir, 'downloads', 'fixture.xlsx.crdownload'), 'partial workbook');
    await w.engine.call('engine.shutdown');
    await w.engine.waitExit();
    await until(() => !w.fake.client, 3000, 'old engine disconnected');

    replacement = new EngineProcess();
    await replacement.call('engine.init', initParams(w.dir, w.endpoint));
    const recovered = (await replacement.call('downloads.list')).downloads;
    assert.equal(recovered.length, 1);
    assert.equal(recovered[0].source, 'reconciled');
    assert.equal(recovered[0].frame_id, undefined);

    w.fake.download('Browser.downloadProgress', { guid, state: 'completed', receivedBytes: 10, totalBytes: 10 });
    const done = await replacement.waitEvent('event.download', p => p.guid === guid && p.state === 'completed');
    assert.equal(done.params.frame_id, undefined);
    assert.equal((await replacement.call('downloads.list')).downloads.find(row => row.guid === guid).frame_id, undefined);
  } finally {
    if (replacement && replacement.child.exitCode === null) {
      await replacement.rpc('engine.shutdown', undefined, 15000).catch(() => {});
      await replacement.waitExit().catch(() => replacement.kill());
    }
    await w.close();
  }
});

test('callers cannot read reserved download evidence through CDP', async () => {
  const w = await startWorld();
  try {
    const denied = await w.engine.rpc('cdp.send', { target: 'browser', method: 'CEDev.downloadTerminals' });
    assert.equal(denied.error.data.refusal, 'forbidden_method');
    assert.equal(w.fake.sent('CEDev.downloadTerminals').length, 0);
  } finally {
    await w.close();
  }
});
