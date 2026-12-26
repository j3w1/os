'use strict';
// Mocked: cdp.send's hard refusals never reach the browser; allowed calls do, and every session
// cdp.send opens is detached again.

const { describe, test, before, after } = require('node:test');
const assert = require('node:assert/strict');
const { startWorld } = require('./support/harness');
const { DEFAULT_CONTEXT } = require('./support/fake-cdp');

const PAGE = 'PAGE0000000000000000000000000001';

describe('cdp.send', () => {
  let w;
  before(async () => { w = await startWorld(); });
  after(async () => { await w.close(); });

  const refusal = async (params, code) => {
    const before = w.fake.log.length;
    const r = await w.engine.rpc('cdp.send', params);
    assert.equal(r.error && r.error.code, -32001, JSON.stringify(params));
    assert.equal(r.error.data.refusal, code);
    const reached = w.fake.log.slice(before).filter(m => m.method === params.method);
    assert.equal(reached.length, 0, `${params.method} reached the browser`);
  };

  test('hard refusals', async () => {
    for (const method of ['Browser.close', 'Browser.crash', 'Browser.crashGpuProcess'])
      for (const target of ['browser', PAGE]) await refusal({ target, method }, 'forbidden_method');
    await refusal({ target: 'browser', method: 'Target.disposeBrowserContext', params: { browserContextId: DEFAULT_CONTEXT } }, 'forbidden_default_context');
    await refusal({ target: 'browser', method: 'Target.disposeBrowserContext', params: {} }, 'forbidden_default_context');
    for (const behavior of ['allow', 'allowAndName', 'deny', undefined])
      await refusal({ target: 'browser', method: 'Browser.setDownloadBehavior', params: { behavior, downloadPath: '/tmp/x' } }, 'forbidden_download_behavior');
    await refusal({ target: PAGE, method: 'Page.setDownloadBehavior', params: { behavior: 'allow', downloadPath: '/tmp/x' } }, 'forbidden_download_behavior');
  });

  test('certificate-error overrides are never sent, for anyone (PES #149 R12)', async () => {
    for (const method of ['Security.setIgnoreCertificateErrors', 'Security.setOverrideCertificateErrors', 'Security.handleCertificateError'])
      for (const target of ['browser', PAGE]) await refusal({ target, method, params: { ignore: true, override: true, eventId: 1, action: 'continue' } }, 'forbidden_method');
    // The rest of the Security domain still reaches the browser.
    assert.deepEqual(await w.engine.call('cdp.send', { target: PAGE, method: 'Security.enable' }), { result: {} });
  });

  test('session plumbing stays with the engine', async () => {
    for (const method of ['Target.attachToTarget', 'Target.attachToBrowserTarget', 'Target.detachFromTarget', 'Target.setAutoAttach', 'Target.autoAttachRelated', 'Target.sendMessageToTarget', 'Target.exposeDevToolsProtocol'])
      await refusal({ target: 'browser', method, params: { targetId: PAGE } }, 'session_management_reserved');
  });

  test('allowed calls reach the browser on their own session', async () => {
    const r = await w.engine.call('cdp.send', { target: 'browser', method: 'Browser.setDownloadBehavior', params: { behavior: 'default', eventsEnabled: true } });
    assert.deepEqual(r, { result: {} });
    const other = await w.engine.call('cdp.send', { target: 'browser', method: 'Target.disposeBrowserContext', params: { browserContextId: 'SOMEOTHERCONTEXT' } });
    assert.deepEqual(other, { result: {} });
    const v = await w.engine.call('cdp.send', { target: 'browser', method: 'Browser.getVersion' });
    assert.equal(v.result.protocolVersion, '1.3');
  });

  test('a page that went elsewhere since the caller checked it is refused right before the send (FINALB-7)', async () => {
    const page = w.fake.targets.get(PAGE);
    const checked = page.url;
    page.url = 'chrome://version/';            // history.back() reached a browser page after the caller's check
    try {
      await refusal({ target: PAGE, method: 'Runtime.evaluate', params: { expression: '1' }, expect_url: checked }, 'target_changed');
    } finally {
      page.url = checked;
    }
    const r = await w.engine.call('cdp.send', { target: PAGE, method: 'Runtime.evaluate', params: { expression: '1' }, expect_url: checked });
    assert.ok(r.result, 'the same URL: sent');
  });

  test('a page call attaches, sends and detaches', async () => {
    const sessionsBefore = w.fake.sessions.size;
    const r = await w.engine.call('cdp.send', { target: PAGE, method: 'Page.getFrameTree' });
    assert.equal(r.result.frameTree.frame.id, PAGE);
    assert.equal(w.fake.sessions.size, sessionsBefore, 'the call\'s session was detached');
    const attach = w.fake.sent('Target.attachToTarget').pop();
    const detach = w.fake.sent('Target.detachFromTarget').pop();
    assert.equal(attach.params.flatten, true);
    assert.ok(detach.params.sessionId);
  });

  test('keep:true keeps one session until cdp.detach', async () => {
    const base = w.fake.sessions.size;
    await w.engine.call('cdp.send', { target: PAGE, method: 'Runtime.evaluate', params: { expression: '1' }, keep: true });
    await w.engine.call('cdp.send', { target: PAGE, method: 'Runtime.evaluate', params: { expression: '2' } });
    assert.equal(w.fake.sessions.size, base + 1);
    assert.deepEqual((await w.engine.call('engine.status')).kept_cdp_targets, [PAGE]);
    assert.deepEqual(await w.engine.call('cdp.detach', { target: PAGE }), { detached: true });
    assert.equal(w.fake.sessions.size, base);
  });

  test('unknown targets, bad methods and timeouts', async () => {
    assert.equal((await w.engine.rpc('cdp.send', { target: 'NOPE', method: 'Runtime.evaluate' })).error.data.refusal, 'target_gone');
    assert.equal((await w.engine.rpc('cdp.send', { target: 'browser', method: 'not a method' })).error.code, -32602);
    assert.equal((await w.engine.rpc('cdp.send', { target: 'browser', method: 'Browser.getVersion', params: [] })).error.code, -32602);
    w.fake.hooks['Browser.getHistograms'] = () => ({ __noReply: true });
    const t = await w.engine.rpc('cdp.send', { target: 'browser', method: 'Browser.getHistograms', timeout_ms: 300 });
    assert.equal(t.error.data.reason, 'timeout');
    w.fake.hooks['Browser.getWindowBounds'] = () => { throw Object.assign(new Error('Browser window not found'), { code: -32000 }); };
    const e = await w.engine.rpc('cdp.send', { target: 'browser', method: 'Browser.getWindowBounds', params: { windowId: 9 } });
    assert.equal(e.error.data.reason, 'cdp_error');
    assert.match(e.error.message, /Browser window not found/);
  });

  test('contexts created through cdp.send are reported, never disposed by the engine', async () => {
    w.fake.hooks['Target.createBrowserContext'] = () => ({ browserContextId: 'DISPOSABLE1' });
    await w.engine.call('cdp.send', { target: 'browser', method: 'Target.createBrowserContext', params: { disposeOnDetach: true } });
    assert.deepEqual((await w.engine.call('engine.status')).created_contexts, ['DISPOSABLE1']);
  });
});

test('created browser contexts deny downloads on the control session and fail closed', async () => {
  const w = await startWorld();
  try {
    // Caller cdp.send refuses Browser.setDownloadBehavior with deny or non-default context resets.
    for (const params of [
      { behavior: 'deny', browserContextId: 'DISPOSABLE-TEST' },
      { behavior: 'default', browserContextId: 'DISPOSABLE-TEST' },
      { behavior: 'default', browserContextId: '' },
    ]) {
      const denied = await w.engine.rpc('cdp.send', {
        target: 'browser', method: 'Browser.setDownloadBehavior', params,
      });
      assert.equal(denied.error && denied.error.code, -32001, JSON.stringify(params));
      assert.equal(denied.error.data.refusal, 'forbidden_download_behavior', JSON.stringify(params));
    }
    // Default-context resets stay allowed on Browser.setDownloadBehavior and Page.setDownloadBehavior.
    const defaultBrowserOk = await w.engine.call('cdp.send', {
      target: 'browser', method: 'Browser.setDownloadBehavior',
      params: { behavior: 'default', browserContextId: DEFAULT_CONTEXT, eventsEnabled: true },
    });
    assert.deepEqual(defaultBrowserOk, { result: {} });
    const defaultPageOk = await w.engine.call('cdp.send', {
      target: PAGE, method: 'Page.setDownloadBehavior', params: { behavior: 'default' },
    });
    assert.deepEqual(defaultPageOk, { result: {} });

    // Page.setDownloadBehavior with behavior:default on a disposable context (or browser target) is refused.
    const ISOLATED_PAGE = 'PAGE0000000000000000000000000002';
    w.fake.addTarget({ targetId: ISOLATED_PAGE, url: 'http://127.0.0.1:9/isolated', title: 'iso', browserContextId: 'DISPOSABLE-TEST' });
    for (const target of [ISOLATED_PAGE, 'browser']) {
      const deniedPage = await w.engine.rpc('cdp.send', {
        target, method: 'Page.setDownloadBehavior', params: { behavior: 'default' },
      });
      assert.equal(deniedPage.error && deniedPage.error.code, -32001, target);
      assert.equal(deniedPage.error.data.refusal, 'forbidden_download_behavior', target);
    }

    // Creating a context denies downloads on the control session while keeping eventsEnabled:true.
    w.fake.hooks['Target.createBrowserContext'] = () => ({ browserContextId: 'DISPOSABLE-TEST' });
    const created = await w.engine.call('cdp.send', {
      target: 'browser', method: 'Target.createBrowserContext', params: { disposeOnDetach: true },
    });
    assert.equal(created.result.browserContextId, 'DISPOSABLE-TEST');
    const denyCalls = w.fake.sent('Browser.setDownloadBehavior').filter(
      m => m.params && m.params.browserContextId === 'DISPOSABLE-TEST',
    );
    assert.equal(denyCalls.length, 1);
    assert.deepEqual(denyCalls[0].params, {
      behavior: 'deny', browserContextId: 'DISPOSABLE-TEST', eventsEnabled: true,
    });
    assert.deepEqual((await w.engine.call('engine.status')).created_contexts, ['DISPOSABLE-TEST']);

    // Default-context download tracking stays active after creating an isolated context (a1.1).
    w.fake.download('Browser.downloadWillBegin', { guid: 'after-isolated', suggestedFilename: 'quote.xlsx' });
    const begun = await w.engine.waitEvent('event.download', p => p.guid === 'after-isolated' && p.state === 'in_progress');
    assert.equal(begun.params.suggested_filename, 'quote.xlsx');
    w.fake.download('Browser.downloadProgress', { guid: 'after-isolated', state: 'completed', receivedBytes: 12, totalBytes: 12 });
    const done = await w.engine.waitEvent('event.download', p => p.guid === 'after-isolated' && p.state === 'completed');
    assert.equal(done.params.received_bytes, 12);

    // Fail-closed: if Browser.setDownloadBehavior fails for a new context, attempt disposal and report error.
    let disposed = null;
    w.fake.hooks['Target.createBrowserContext'] = () => ({ browserContextId: 'DISPOSABLE-FAIL' });
    w.fake.hooks['Browser.setDownloadBehavior'] = (p) => {
      if (p && p.browserContextId === 'DISPOSABLE-FAIL') {
        throw Object.assign(new Error('download deny failed'), { code: -32000 });
      }
      return {};
    };
    w.fake.hooks['Target.disposeBrowserContext'] = (p) => { disposed = p; return {}; };
    const failed = await w.engine.rpc('cdp.send', {
      target: 'browser', method: 'Target.createBrowserContext', params: { disposeOnDetach: true },
    });
    assert.ok(failed.error, 'context creation must fail when download deny fails');
    assert.deepEqual(disposed, { browserContextId: 'DISPOSABLE-FAIL' });
    assert.deepEqual((await w.engine.call('engine.status')).created_contexts, ['DISPOSABLE-TEST']);

    // Even when cleanup disposal also fails, the RPC still fails closed, logs diagnostics, does not track
    // the context, and blocks Target.createTarget on the unconfirmed context until disposal succeeds (a6.2).
    w.fake.hooks['Target.disposeBrowserContext'] = () => { throw Object.assign(new Error('dispose failed'), { code: -32000 }); };
    const failedBoth = await w.engine.rpc('cdp.send', {
      target: 'browser', method: 'Target.createBrowserContext', params: { disposeOnDetach: true },
    });
    assert.ok(failedBoth.error, 'context creation must still fail when disposal also fails');
    await new Promise(r => setTimeout(r, 40));
    assert.match(w.engine.stderr, /context download-deny cleanup failed/);
    assert.deepEqual((await w.engine.call('engine.status')).created_contexts, ['DISPOSABLE-TEST']);
    const beforeCreateTarget = w.fake.log.length;
    const blockedTarget = await w.engine.rpc('cdp.send', {
      target: 'browser', method: 'Target.createTarget',
      params: { url: 'about:blank', browserContextId: 'DISPOSABLE-FAIL' },
    });
    assert.equal(blockedTarget.error && blockedTarget.error.code, -32001);
    assert.equal(blockedTarget.error.data.refusal, 'forbidden_download_behavior');
    assert.equal(w.fake.log.slice(beforeCreateTarget).filter(m => m.method === 'Target.createTarget').length, 0);

    // Shared deadline across create + deny: return timeout on the original deadline without waiting on
    // slow disposal, while still scheduling disposal in the background (a6.1, a8.2).
    let timedOutDisposed = null;
    const delayedReply = (fake, sessionId, payload, delayMs) => {
      const id = JSON.parse(fake.log[fake.log.length - 1].raw).id;
      setTimeout(() => fake._reply(id, sessionId, payload), delayMs);
      return { __noReply: true };
    };
    w.fake.hooks['Target.createBrowserContext'] = (p, { session, fake }) =>
      delayedReply(fake, session.id, { browserContextId: 'DISPOSABLE-SLOW' }, 40);
    w.fake.hooks['Browser.setDownloadBehavior'] = (p) => {
      if (p && p.browserContextId === 'DISPOSABLE-SLOW') return { __noReply: true };
      return {};
    };
    w.fake.hooks['Target.disposeBrowserContext'] = (p, { session, fake }) => {
      timedOutDisposed = p;
      return delayedReply(fake, session.id, {}, 300);
    };
    const t0 = Date.now();
    const timedOut = await w.engine.rpc('cdp.send', {
      target: 'browser', method: 'Target.createBrowserContext',
      params: { disposeOnDetach: true }, timeout_ms: 100,
    });
    const elapsed = Date.now() - t0;
    assert.equal(timedOut.error && timedOut.error.data.reason, 'timeout');
    assert.ok(elapsed < 250, `timeout waited on disposal (${elapsed}ms)`);
    await new Promise(r => setTimeout(r, 40));
    assert.deepEqual(timedOutDisposed, { browserContextId: 'DISPOSABLE-SLOW' });
    assert.deepEqual((await w.engine.call('engine.status')).created_contexts, ['DISPOSABLE-TEST']);

    // Protocol error on Target.createBrowserContext preserves shared cdpFailure mapping (a8.3).
    w.fake.hooks['Target.createBrowserContext'] = () => { throw Object.assign(new Error('session closed'), { code: -32000 }); };
    const closedErr = await w.engine.rpc('cdp.send', {
      target: 'browser', method: 'Target.createBrowserContext', params: { disposeOnDetach: true },
    });
    assert.equal(closedErr.error && closedErr.error.data.reason, 'target_gone');

    // Late Target.createBrowserContext reply after timeout is disposed and unconfirmed IDs are blocked (a7.2).
    let lateDisposed = null;
    w.fake.hooks['Target.createBrowserContext'] = (p, { session, fake }) =>
      delayedReply(fake, session.id, { browserContextId: 'DISPOSABLE-LATE' }, 200);
    w.fake.hooks['Target.disposeBrowserContext'] = (p) => { lateDisposed = p; return {}; };
    const lateTimeout = await w.engine.rpc('cdp.send', {
      target: 'browser', method: 'Target.createBrowserContext',
      params: { disposeOnDetach: true }, timeout_ms: 60,
    });
    assert.equal(lateTimeout.error && lateTimeout.error.data.reason, 'timeout');
    // Unconfirmed non-default context ID is refused by Target.createTarget allow-list even before late reply.
    const blockedUnknown = await w.engine.rpc('cdp.send', {
      target: 'browser', method: 'Target.createTarget',
      params: { url: 'about:blank', browserContextId: 'DISPOSABLE-LATE' },
    });
    assert.equal(blockedUnknown.error && blockedUnknown.error.data.refusal, 'forbidden_download_behavior');
    await new Promise(r => setTimeout(r, 260));
    assert.deepEqual(lateDisposed, { browserContextId: 'DISPOSABLE-LATE' });
    assert.deepEqual((await w.engine.call('engine.status')).created_contexts, ['DISPOSABLE-TEST']);
  } finally {
    await w.close();
  }
});

test('cold browser-session attach counts against timeout and deduplicates retries (a7.1, a8.1)', async () => {
  const w = await startWorld();
  try {
    let releaseAttach = null;
    let attachCalls = 0;
    w.fake.hooks['Target.attachToBrowserTarget'] = (p, { session, fake }) => {
      attachCalls += 1;
      const id = JSON.parse(fake.log[fake.log.length - 1].raw).id;
      releaseAttach = () => {
        const s = fake._newSession(session, 'browser');
        fake._reply(id, session.id, { sessionId: s.id });
      };
      return { __noReply: true };
    };
    const r1 = await w.engine.rpc('cdp.send', {
      target: 'browser', method: 'Target.createBrowserContext',
      params: { disposeOnDetach: true }, timeout_ms: 60,
    });
    assert.equal(r1.error && r1.error.data.reason, 'timeout');
    const r2 = await w.engine.rpc('cdp.send', {
      target: 'browser', method: 'Target.createBrowserContext',
      params: { disposeOnDetach: true }, timeout_ms: 60,
    });
    assert.equal(r2.error && r2.error.data.reason, 'timeout');
    assert.equal(attachCalls, 1, 'retried cold calls must share one in-flight browser attach');
    assert.equal(w.fake.sent('Target.createBrowserContext').length, 0);
    releaseAttach();
    const warm = await w.engine.call('cdp.send', { target: 'browser', method: 'Browser.getVersion' });
    assert.ok(warm.result && warm.result.product);
    assert.equal(attachCalls, 1);
    assert.deepEqual((await w.engine.call('engine.status')).created_contexts, []);
  } finally {
    await w.close();
  }
});
