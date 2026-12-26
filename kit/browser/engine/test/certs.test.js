'use strict';
// Mocked (PES #149 R12 c): what the engine tells the controller about certificates. page.certificate reads a tab's
// certificate state from Chromium's visible security state (an interstitial's host, net error, leaf SHA-256 and whether
// Chromium lets it proceed); page.cert_proceed runs Chromium's own proceed only for the same host and leaf on an
// interstitial Chromium lets proceed; a main frame that commits a certificate interstitial and any document that loads
// although its certificate has an error (page or out-of-process iframe) are reported as event.certificate; and
// page.login_fields says per field whether its document loaded so. The certificates are synthetic bytes.

const { describe, test, before, after } = require('node:test');
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const { EventEmitter } = require('node:events');
const { startWorld, until } = require('./support/harness');
const { Pages, leafSha256, httpsHost } = require('../lib/pages');
const { Engine } = require('../lib/engine');

const PAGE = 'PAGECERT000000000000000000000001';
const OTHER = 'PAGECERT000000000000000000000002';
const OOPIF = 'IFRAMECERT0000000000000000000001';
const LEAF = Buffer.from('synthetic leaf certificate for 192.168.99.20').toString('base64');
const CA = Buffer.from('synthetic issuer certificate').toString('base64');
const NEW_LEAF = Buffer.from('another synthetic leaf certificate').toString('base64');
const sha = b64 => crypto.createHash('sha256').update(Buffer.from(b64, 'base64')).digest('hex');

function interstitialSecurity(leaf = LEAF, error = 'net::ERR_CERT_AUTHORITY_INVALID') {
  return { securityState: 'insecure', securityStateIssueIds: ['cert-missing-subject-alt-name'],
    certificateSecurityState: { protocol: 'TLS 1.3', keyExchange: '', cipher: 'AES_128_GCM', certificate: [leaf, CA],
      subjectName: '192.168.99.20', issuer: 'synthetic', validFrom: 0, validTo: 1, certificateNetworkError: error,
      certificateHasWeakSignature: false, certificateHasSha1Signature: false, modernSSL: true, obsoleteSslProtocol: false,
      obsoleteSslKeyExchange: false, obsoleteSslCipher: false, obsoleteSslSignature: false } };
}

function world() {
  return [
    { targetId: PAGE, url: 'https://192.168.99.20/', title: 'Privacy error',
      frames: [{ id: PAGE, url: 'chrome-error://chromewebdata/', unreachableUrl: 'https://192.168.99.20/', securityOrigin: '://', loaderId: 'L-ERR' }],
      security: interstitialSecurity(), interstitial: { overridable: false, controller: true } },
    { targetId: OTHER, url: 'https://nas.lan:8443/', title: 'nas',
      frames: [
        { id: OTHER, url: 'https://nas.lan:8443/', securityOrigin: 'https://nas.lan:8443', loaderId: 'L-NAS' },
      ],
      nodes: [{ backendNodeId: 40, frameId: OTHER, nodeName: 'INPUT', attributes: ['type', 'password'], state: { type: 'password', form: 0 } }],
      certificates: { 'https://nas.lan:8443': [LEAF, CA] } },
    { targetId: OOPIF, type: 'iframe', parentFrameId: OTHER, url: 'https://cam.lan/', title: '',
      frames: [{ id: OOPIF, url: 'https://cam.lan/', securityOrigin: 'https://cam.lan', loaderId: 'L-CAM' }],
      certificates: { 'https://cam.lan': [NEW_LEAF] } },
  ];
}

describe('certificate helpers', () => {
  test('the leaf digest is the SHA-256 of the DER, and only an https host is a ledger host', () => {
    assert.equal(leafSha256(LEAF), sha(LEAF));
    for (const bad of [undefined, '', 'not base64!', 7]) assert.equal(leafSha256(bad), null);
    assert.equal(httpsHost('https://192.168.99.20:8443/x'), '192.168.99.20');
    assert.equal(httpsHost('https://[FD00::1]/'), 'fd00::1');
    assert.equal(httpsHost('https://NAS.lan/'), 'nas.lan');
    for (const bad of ['http://192.168.99.20/', 'chrome-error://chromewebdata/', 'nonsense', undefined]) assert.equal(httpsHost(bad), null);
  });
});

describe('agent CDP backstop before asynchronous certificate reads (re-check B1)', () => {
  test('non-certificate classifications release only the current verified loader; unknown reads keep holding', async () => {
    const events = [];
    const e = new Engine({ notify: (method, params) => events.push({ method, params }) });
    let answer;
    e.pages = { certificate: async () => new Promise(resolve => { answer = resolve; }) };
    const frame = loaderId => ({ url: 'chrome-error://chromewebdata/', unreachableUrl: 'https://nas.lan/', loaderId });
    e._mainFrame(PAGE, frame('A'));
    const old = e.certificate({ target_id: PAGE });
    e._mainFrame(PAGE, frame('B'));
    answer({ loader_id: 'A', interstitial: false, document_verified: true });
    await old;
    assert.equal(e.httpsErrors.get(PAGE), 'B');
    assert.deepEqual(events, []);
    const unknown = e.certificate({ target_id: PAGE });
    answer({ loader_id: 'B', interstitial: false, document_verified: false });
    await unknown;
    assert.equal(e.httpsErrors.get(PAGE), 'B', 'an unverified/timeout answer is no release');
    const current = e.certificate({ target_id: PAGE });
    answer({ loader_id: 'B', interstitial: false, document_verified: true });
    await current;
    assert.equal(e.httpsErrors.size, 0);
    assert.deepEqual(events, [{ method: 'event.certificate', params: { state: 'none', target_id: PAGE, loader_id: 'B' } }]);
  });

  test('a security read spanning a navigation cannot classify the old error document', async () => {
    const s = new EventEmitter();
    let loader = 'A';
    s.detach = async () => {};
    s.send = async method => {
      if (method === 'Page.getFrameTree') return { frameTree: { frame: { id: PAGE, loaderId: loader,
        url: 'chrome-error://chromewebdata/', unreachableUrl: 'https://nas.lan/' } } };
      if (method === 'Security.enable') {
        s.emit('Security.visibleSecurityStateChanged', { visibleSecurityState: { securityState: 'neutral' } });
        loader = 'B';
      }
      return {};
    };
    const p = new Pages({ control: { attachChild: async () => s }, isTarget: async () => ({ type: 'page' }) });
    await assert.rejects(p.certificate({ target_id: PAGE }), err => err.data.refusal === 'certificate_changed');
  });

  test('an HTTPS error main frame blocks every agent target while its leaf read is pending', async () => {
    const watcher = new EventEmitter();
    watcher.send = async () => ({});
    const sent = [];
    const e = new Engine({ notify: () => {}, diag: () => {} });
    e.state = 'connected';
    e.control = { attachChild: async () => watcher };
    e._interstitial = async () => new Promise(() => {}); // Security state has not answered yet
    e.sessions = { browserSession: async () => ({ send: async method => { sent.push(method); return {}; } }) };
    await e._watch(PAGE);
    watcher.emit('Page.frameNavigated', { frame: { id: PAGE, url: 'chrome-error://chromewebdata/',
      unreachableUrl: 'https://nas.lan/', loaderId: 'ERR' } });
    for (const target of ['browser', PAGE, OTHER])
      await assert.rejects(e.cdpSend({ target, method: 'Runtime.evaluate', params: {}, agent: true }),
        err => err.data.refusal === 'certificate_interstitial');
    assert.deepEqual(sent, []);
    await e.cdpSend({ target: 'browser', method: 'Target.getTargets' }); // controller's own guard still works
    watcher.emit('Page.frameNavigated', { frame: { id: PAGE, url: 'about:blank', loaderId: 'LEFT' } });
    await e.cdpSend({ target: 'browser', method: 'Target.getTargets', agent: true });
    assert.equal(sent.length, 2);
  });

  test('a warning learned during session attachment is checked again before dispatch', async () => {
    const e = new Engine({ notify: () => {}, diag: () => {} });
    e.state = 'connected';
    let sent = false;
    e.sessions = { browserSession: async () => {
      e._mainFrame(PAGE, { url: 'chrome-error://chromewebdata/', unreachableUrl: 'https://nas.lan/' });
      return { send: async () => { sent = true; } };
    } };
    await assert.rejects(e.cdpSend({ target: 'browser', method: 'Target.getTargets', agent: true }),
      err => err.data.refusal === 'certificate_interstitial');
    assert.equal(sent, false);
  });
});

describe('documents already loaded when a watcher attaches (re-check B2)', () => {
  for (const leaf of [sha(LEAF), null]) test('an unobserved error document is reported after both enables, leaf ' + !!leaf, async () => {
    const watcher = new EventEmitter();
    let pageReady, networkReady;
    const frame = { id: OTHER, url: 'https://nas.lan/', loaderId: 'LOADED-EARLY' };
    watcher.send = async method => {
      if (method === 'Page.enable') return new Promise(resolve => { pageReady = resolve; });
      if (method === 'Network.enable') return new Promise(resolve => { networkReady = resolve; });
      if (method === 'Page.getFrameTree') return { frameTree: { frame } };
      return {};
    };
    const events = [];
    const e = new Engine({ notify: (method, params) => events.push({ method, params }), diag: () => {} });
    e.state = 'connected';
    e.control = { attachChild: async () => watcher };
    e.pages = {
      _frames: async () => ({ sessions: new Map([[OTHER, watcher]]), frames: [{ frame_id: OTHER, host_target_id: OTHER,
        parent_frame_id: null, url: frame.url, loader_id: frame.loaderId }] }),
      _certState: async () => ({ host: 'nas.lan', loader_id: frame.loaderId, certificate_error: true,
        leaf_sha256: leaf, interstitial: false }),
      _release: async () => {}, certificate: async () => ({ interstitial: false }),
    };
    const attaching = e._watch(OTHER);
    await until(() => pageReady && networkReady);
    assert.equal(events.length, 0);
    pageReady();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(events.length, 0, 'Network.enable has not answered yet');
    networkReady();
    await attaching;
    const reported = events.filter(m => m.method === 'event.certificate' && m.params.state === 'loaded');
    assert.equal(reported.length, 1);
    assert.equal(reported[0].params.certificate_error, true);
    assert.equal(reported[0].params.remote_address, null, 'never invent an address for a missed response');
    assert.equal(reported[0].params.leaf_sha256, leaf);
    assert.equal(reported[0].params.main_frame, true);
    await e._inspectWatched(OTHER, 'page');
    assert.equal(events.length, 1, 'a second scan does not report the same document twice');
  });
});

describe('proceed is bound to the document checked (B2)', () => {
  async function attempt(changeAt, change = 'navigation') {
    const s = new EventEmitter();
    let loader = 'A', leaf = LEAF, uniqueId = 'context-A', proceeded = 0, injected = false, reads = 0;
    const context = () => ({ id: 7, uniqueId, auxData: { frameId: PAGE, isDefault: true } });
    const inject = () => {
      injected = true;
      if (change === 'cleared') s.emit('Runtime.executionContextsCleared', {});
      else s.emit('Runtime.executionContextDestroyed', { executionContextId: 7, executionContextUniqueId: uniqueId });
      if (change !== 'destroyed' && change !== 'cleared') {
        uniqueId = 'context-B';
        if (change === 'navigation') { loader = 'B'; leaf = NEW_LEAF; }
        s.emit('Runtime.executionContextCreated', { context: context() });
      } else uniqueId = null;
    };
    s.detach = async () => {};
    s.send = async (method, p = {}) => {
      let result = {};
      let step = method;
      if (method === 'Runtime.enable') s.emit('Runtime.executionContextCreated', { context: context() });
      if (method === 'Page.getFrameTree') {
        step += ':' + (++reads);
        result = { frameTree: { frame: { id: PAGE, loaderId: loader, url: 'chrome-error://chromewebdata/', unreachableUrl: 'https://nas.lan/' } } };
      }
      if (method === 'Security.enable') s.emit('Security.visibleSecurityStateChanged', { visibleSecurityState: interstitialSecurity(leaf) });
      if (method === 'Runtime.evaluate') {
        step = p.expression.includes('/*ce:proceed*/') ? 'proceed' : 'interstitial';
        if (step === 'proceed') {
          if (changeAt === 'proceed') inject();
          if (p.uniqueContextId && p.uniqueContextId !== uniqueId) throw new Error('context gone');
          proceeded++;
        }
        result = { result: { value: { overridable: true, controller: true } } };
      }
      if (!injected && step === changeAt) inject();
      return result;
    };
    const pages = new Pages({ control: { attachChild: async () => s }, isTarget: async () => ({ type: 'page' }) });
    let refusal = null;
    try { await pages.cert_proceed({ target_id: PAGE, host: 'nas.lan', sha256: sha(LEAF) }); }
    catch (e) { refusal = e.data && e.data.refusal; }
    return { proceeded, refusal, injected };
  }

  for (const step of ['Runtime.enable', 'Page.getFrameTree:1', 'Page.getFrameTree:2', 'Security.enable', 'Security.disable',
    'interstitial', 'Page.getFrameTree:3', 'proceed']) {
    test('navigation at ' + step + ' never proceeds the new document', async () => {
      const result = await attempt(step);
      assert.equal(result.proceeded, 0);
      assert.equal(result.refusal, 'certificate_changed');
      assert.equal(result.injected, true);
    });
  }
  for (const change of ['destroyed', 'cleared', 'context replaced']) {
    test(change + ' during the read refuses even with the same loader', async () => {
      assert.deepEqual(await attempt('interstitial', change), { proceeded: 0, refusal: 'certificate_changed', injected: true });
    });
  }
});

describe('page.certificate and page.cert_proceed', () => {
  let w;
  before(async () => { w = await startWorld({ pages: world() }); });
  after(async () => { await w.close(); });

  test('an interstitial: its host, error and leaf from Chromium, and whether it may proceed', async () => {
    const got = await w.engine.call('page.certificate', { target_id: PAGE });
    assert.deepEqual(got, { target_id: PAGE, loader_id: 'L-ERR', interstitial: true, host: '192.168.99.20',
      error: 'net::ERR_CERT_AUTHORITY_INVALID', leaf_sha256: sha(LEAF), chain_length: 2, overridable: false,
      certificate_error: true, document_verified: true });
    // Attachment now verifies pre-existing documents too. Let those concurrent reads release Security.
    await until(() => w.fake.sent('Security.disable').length === w.fake.sent('Security.enable').length,
      5000, 'every certificate read disables Security again');
    const enabled = w.fake.sent('Security.enable').length;
    assert.ok(enabled >= 1);
    assert.equal(w.fake.sent('Security.disable').length, enabled, 'Security is disabled again');
  });

  test('an error page that is no certificate error, and a page that loaded, are no interstitial', async () => {
    const t = w.fake.targets.get(PAGE);
    t.security = interstitialSecurity(LEAF, 'net::ERR_NAME_NOT_RESOLVED');
    assert.equal((await w.engine.call('page.certificate', { target_id: PAGE })).interstitial, false);
    t.security = interstitialSecurity();
    const loaded = await w.engine.call('page.certificate', { target_id: OTHER });
    assert.equal(loaded.interstitial, false);
    assert.equal(loaded.host, 'nas.lan');
    assert.equal(loaded.overridable, null);
  });

  test('proceed: only while Chromium lets it, for the same host and leaf; Chromium\'s own controller does it', async () => {
    const t = w.fake.targets.get(PAGE);
    const proceed = (over = {}) => w.engine.rpc('page.cert_proceed', { target_id: PAGE, host: '192.168.99.20', sha256: sha(LEAF), ...over });
    assert.deepEqual((await proceed()).error.data, { refusal: 'not_overridable' });
    t.interstitial = { overridable: true, controller: true };
    assert.deepEqual((await proceed({ sha256: sha(NEW_LEAF) })).error.data, { refusal: 'certificate_changed' });
    assert.deepEqual((await proceed({ host: '192.168.99.21' })).error.data, { refusal: 'host_changed' });
    assert.equal(t.proceeded || 0, 0, 'nothing proceeded on a refusal');
    t.security = interstitialSecurity(NEW_LEAF);
    assert.deepEqual((await proceed()).error.data, { refusal: 'certificate_changed' }, 'a changed certificate needs a new acceptance');
    t.security = interstitialSecurity();
    assert.deepEqual(await w.engine.call('page.cert_proceed', { target_id: PAGE, host: '192.168.99.20', sha256: sha(LEAF) }),
      { proceeded: true, host: '192.168.99.20', sha256: sha(LEAF), loader_id: 'L-ERR' });
    assert.equal(t.proceeded, 1);
    const sent = w.fake.sent('Runtime.evaluate').map(m => m.params.expression).filter(e => e.includes('proceed()'));
    assert.deepEqual(sent, ['/*ce:proceed*/ certificateErrorPageController.proceed()']);
    const proceedCall = w.fake.sent('Runtime.evaluate').find(m => m.params.expression.includes('/*ce:proceed*/'));
    assert.equal(typeof proceedCall.params.uniqueContextId, 'string', 'proceed is addressed to the checked document');
    assert.equal(proceedCall.params.contextId, undefined, 'no reusable numeric context id');
    assert.deepEqual((await w.engine.rpc('page.cert_proceed', { target_id: OTHER, host: 'nas.lan', sha256: sha(LEAF) })).error.data,
      { refusal: 'not_interstitial' });
    assert.equal((await w.engine.rpc('page.cert_proceed', { target_id: PAGE, host: '192.168.99.20', sha256: 'ABC' })).error.code, -32602);
    t.interstitial = { overridable: false, controller: true };
    // Never a global override, for anyone.
    for (const method of ['Security.setIgnoreCertificateErrors', 'Security.setOverrideCertificateErrors', 'Security.handleCertificateError'])
      assert.deepEqual((await w.engine.rpc('cdp.send', { target: PAGE, method, params: {} })).error.data, { refusal: 'forbidden_method' });
  });

  test('a main frame that commits a certificate interstitial is reported with its host and leaf', async () => {
    const { until: wait } = require('./support/harness');
    await wait(() => w.fake.sessionsFor(OTHER).some(s => s.page && !(s.parent && s.parent.autoChildren.has(s.id))), 5000, 'a Page watcher');
    const mark = w.engine.mark();
    const t = w.fake.targets.get(OTHER);
    t.security = interstitialSecurity(NEW_LEAF, 'net::ERR_CERT_DATE_INVALID');
    t.interstitial = { overridable: false, controller: true };
    w.fake.frameNavigated(OTHER, { url: 'chrome-error://chromewebdata/', unreachableUrl: 'https://nas.lan:8443/', loaderId: 'L-NAS-ERR' });
    const ev = await w.engine.waitEventAfter(mark, 'event.certificate', p => p.target_id === OTHER);
    const navigation = w.engine.messages.slice(mark).find(m => m.method === 'event.navigation' && m.params.target_id === OTHER);
    assert.equal(navigation.params.unreachable_url, 'https://nas.lan:8443/', 'the pending warning reaches the controller before its leaf');
    assert.deepEqual(ev.params, { state: 'interstitial', target_id: OTHER, frame_id: OTHER, main_frame: true,
      loader_id: 'L-NAS-ERR', host: 'nas.lan', error: 'net::ERR_CERT_DATE_INVALID', leaf_sha256: sha(NEW_LEAF) });
    // A plain network error page explicitly clears only its own pending loader.
    const quiet = w.engine.mark();
    t.security = { securityState: 'neutral', securityStateIssueIds: [] };
    w.fake.frameNavigated(OTHER, { url: 'chrome-error://chromewebdata/', unreachableUrl: 'https://gone.lan/', loaderId: 'L-GONE' });
    await new Promise(r => setTimeout(r, 300));
    assert.deepEqual(w.engine.messages.slice(quiet).filter(m => m.method === 'event.certificate').map(m => m.params),
      [{ state: 'none', target_id: OTHER, loader_id: 'L-GONE' }]);
    await w.engine.call('cdp.send', { target: 'browser', method: 'Target.getTargets', agent: true });
    w.fake.frameNavigated(OTHER, { url: 'https://nas.lan:8443/', securityOrigin: 'https://nas.lan:8443', loaderId: 'L-NAS' });
  });
});

describe('documents that load although their certificate has an error', () => {
  let w;
  before(async () => { w = await startWorld({ pages: world() }); });
  after(async () => { await w.close(); });

  const watching = target => until(() => w.fake.sessionsFor(target).some(s => s.network && !(s.parent && s.parent.autoChildren.has(s.id))),
    5000, 'a Network watcher on ' + target);

  test('a page\'s document: reported with its leaf, and its login fields say so', async () => {
    await watching(OTHER);
    const fields = async () => (await w.engine.call('page.login_fields', { target_id: OTHER })).fields.map(f => f.certificate_error);
    assert.deepEqual(await fields(), [null], 'no response seen: unknown');
    const mark = w.engine.mark();
    w.fake.documentResponse(OTHER, { frameId: OTHER, loaderId: 'L-NAS', remoteIPAddress: '192.168.99.28', url: 'https://nas.lan:8443/', securityState: 'insecure' });
    const ev = await w.engine.waitEventAfter(mark, 'event.certificate', p => p.state === 'loaded');
    assert.deepEqual(ev.params, { state: 'loaded', target_id: OTHER, frame_id: OTHER, main_frame: true, loader_id: 'L-NAS',
      host: 'nas.lan', error: null, leaf_sha256: sha(LEAF), remote_address: '192.168.99.28' });
    assert.deepEqual(await fields(), [true]);
    const field = (await w.engine.call('page.login_fields', { target_id: OTHER })).fields[0];
    assert.equal(field.certificate_state, 'error');
    assert.equal(field.leaf_sha256, sha(LEAF), 'the field carries its own document leaf');
    // A secure https document, and a plain http one, are no certificate error.
    const quiet = w.engine.mark();
    w.fake.documentResponse(OTHER, { frameId: OTHER, loaderId: 'L-NAS', remoteIPAddress: '192.168.99.28', url: 'https://nas.lan:8443/', securityState: 'secure' });
    await until(async () => (await fields())[0] === false, 5000, 'the document to be secure');
    w.fake.documentResponse(OTHER, { frameId: OTHER, loaderId: 'L-HTTP', url: 'http://nas.lan/', securityState: 'insecure' });
    await new Promise(r => setTimeout(r, 200));
    assert.equal(w.engine.messages.slice(quiet).filter(m => m.method === 'event.certificate').length, 0);
  });

  test('an out-of-process iframe\'s document is reported for the tab that shows it', async () => {
    await watching(OOPIF);
    const mark = w.engine.mark();
    w.fake.documentResponse(OOPIF, { frameId: OOPIF, loaderId: 'L-CAM', url: 'https://cam.lan/', securityState: 'insecure' });
    const ev = await w.engine.waitEventAfter(mark, 'event.certificate', p => p.frame_id === OOPIF);
    assert.deepEqual(ev.params, { state: 'loaded', target_id: OTHER, frame_id: OOPIF, main_frame: false, loader_id: 'L-CAM',
      host: 'cam.lan', error: null, leaf_sha256: sha(NEW_LEAF), remote_address: null });
  });

  test('a document whose certificate Chromium does not give is reported with no leaf (the controller closes it)', async () => {
    const mark = w.engine.mark();
    w.fake.documentResponse(OTHER, { frameId: OTHER, loaderId: 'L-NAS2', url: 'https://unknown.lan/', securityState: 'insecure-broken' });
    const ev = await w.engine.waitEventAfter(mark, 'event.certificate', p => p.loader_id === 'L-NAS2');
    assert.equal(ev.params.leaf_sha256, null);
    assert.equal(ev.params.host, 'unknown.lan');
  });
});

describe('document certificate eligibility (B3/B4)', () => {
  test('unknown HTTPS follows all of the shared private-host ranges, mapped IPv4 included', () => {
    const pages = new Pages({});
    for (const host of ['10.0.0.1', '172.16.0.1', '192.168.99.20', '169.254.0.1', '[fd00::5]', '[fe80::5]',
      '[::ffff:192.168.99.20]', 'nas.lan', 'nas.local', 'nas.home.arpa'])
      assert.throws(() => pages._fillCertificate({}, 'https://' + host), e => e.data.refusal === 'certificate_unknown');
    for (const host of ['example.test', '100.64.0.16', '172.32.0.1', '[fc00::5]', 'localhost'])
      assert.doesNotThrow(() => pages._fillCertificate({}, 'https://' + host));
  });
  test('a response is pending synchronously, then pins its own leaf; failed lookups remain ineligible', async () => {
    const events = [];
    const e = new Engine({ notify: (method, params) => events.push({ method, params }) });
    let resolveLeaf;
    const pending = new Promise(r => { resolveLeaf = r; });
    const session = { send: async method => method === 'Page.getFrameTree'
      ? { frameTree: { frame: { id: OTHER, loaderId: 'L-NAS' } } } : pending };
    const response = { type: 'Document', frameId: OTHER, loaderId: 'L-NAS',
      response: { url: 'https://nas.lan/', securityState: 'insecure', remoteIPAddress: '192.168.99.20' } };
    e._documentResponse(OTHER, response, session, OTHER, 'page');
    assert.deepEqual(e.certificateOf(OTHER, 'L-NAS'), { certificate_error: true, certificate_state: 'pending', leaf_sha256: null });
    resolveLeaf({ tableNames: [LEAF] });
    await until(() => events.length === 1, 2000, 'the leaf lookup');
    assert.deepEqual(e.certificateOf(OTHER, 'L-NAS'), { certificate_error: true, certificate_state: 'error', leaf_sha256: sha(LEAF) });
    session.send = async method => {
      if (method === 'Page.getFrameTree') return { frameTree: { frame: { id: OTHER, loaderId: 'L-NAS' } } };
      throw new Error('synthetic lookup failure');
    };
    e._documentResponse(OTHER, response, session, OTHER, 'page');
    await until(() => e.certificateOf(OTHER, 'L-NAS').certificate_state !== 'pending', 2000, 'the failed lookup');
    assert.equal(e.certificateOf(OTHER, 'L-NAS').leaf_sha256, null);
  });

  test('a lookup that spans a navigation never assigns the later document leaf', async () => {
    const e = new Engine({ notify: () => {} });
    let loader = 'A';
    const session = { send: async method => {
      if (method === 'Page.getFrameTree') return { frameTree: { frame: { id: OTHER, loaderId: loader } } };
      loader = 'B';
      return { tableNames: [NEW_LEAF] };
    } };
    e._documentResponse(OTHER, { type: 'Document', frameId: OTHER, loaderId: 'A',
      response: { url: 'https://nas.lan/', securityState: 'insecure' } }, session, OTHER, 'page');
    await until(() => e.certificateOf(OTHER, 'A').certificate_state !== 'pending', 2000, 'the changed document');
    assert.equal(e.certificateOf(OTHER, 'A').leaf_sha256, null);
    assert.equal(e.certificateOf(OTHER, 'B').certificate_state, 'unknown');
  });

  test('fill checks pending, unknown private HTTPS, and the authorized document leaf again just before insert', async () => {
    const w = await startWorld({ pages: world() });
    try {
      const params = { target_id: OTHER, frame_id: OTHER, backend_node_id: 40, loader_id: 'L-NAS',
        expected_origin: 'https://nas.lan:8443', value: crypto.randomBytes(16).toString('hex') };
      async function refused(code, extra = {}) {
        const before = w.fake.sent('Input.insertText').length;
        const result = await w.engine.rpc('page.fill_secret', { ...params, ...extra });
        assert.equal(result.error && result.error.data.refusal, code);
        assert.equal(w.fake.sent('Input.insertText').length, before);
      }
      await refused('certificate_unknown');
      // Keep the certificate lookup pending without delaying other controller/engine calls.
      w.fake.hooks['Network.getCertificate'] = () => ({ __noReply: true });
      await until(() => w.fake.sessionsFor(OTHER).some(s => s.network), 2000, 'the response watcher');
      w.fake.documentResponse(OTHER, { frameId: OTHER, loaderId: 'L-NAS', url: 'https://nas.lan:8443/',
        remoteIPAddress: '192.168.99.20', securityState: 'insecure' });
      await until(async () => (await w.engine.call('page.login_fields', { target_id: OTHER })).fields[0].certificate_error === true,
        2000, 'the document response');
      await refused('certificate_pending', { certificate: { host: 'nas.lan', sha256: sha(LEAF) } });
      delete w.fake.hooks['Network.getCertificate'];
      w.fake.documentResponse(OTHER, { frameId: OTHER, loaderId: 'L-NAS', url: 'https://nas.lan:8443/',
        remoteIPAddress: '192.168.99.20', securityState: 'insecure' });
      await until(async () => (await w.engine.call('page.login_fields', { target_id: OTHER })).fields[0].leaf_sha256 === sha(LEAF),
        2000, 'the resolved leaf');
      await refused('certificate_unaccepted');
      await refused('certificate_unaccepted', { certificate: { host: 'nas.lan', sha256: sha(NEW_LEAF) } });
      assert.equal((await w.engine.call('page.fill_secret', { ...params, certificate: { host: 'nas.lan', sha256: sha(LEAF) } })).filled, true);
      // A new response observation while the fill waits in DOM.focus must still be checked at dispatch.
      w.fake.hooks['DOM.focus'] = () => {
        w.fake.documentResponse(OTHER, { frameId: OTHER, loaderId: 'L-NAS', url: 'https://nas.lan:8443/', securityState: 'secure' });
      };
      await refused('certificate_unaccepted', { certificate: { host: 'nas.lan', sha256: sha(LEAF) } });
    } finally { await w.close(); }
  });

  test('reattach rescans loaded main documents and OOPIFs; unverifiable same-process frames stay unknown', async () => {
    const pages = world();
    pages[1].security = interstitialSecurity();
    pages[1].frames.push({ id: 'SAME', parentId: OTHER, loaderId: 'L-SAME', url: 'https://same.lan/', securityOrigin: 'https://same.lan' });
    pages[2].security = interstitialSecurity(NEW_LEAF);
    const w = await startWorld({ pages });
    try {
      const got = await w.engine.call('page.certificate_documents', { target_id: OTHER });
      assert.equal(got.documents.find(d => d.frame_id === OTHER).certificate_error, true);
      assert.equal(got.documents.find(d => d.frame_id === OTHER).leaf_sha256, sha(LEAF));
      assert.equal(got.documents.find(d => d.frame_id === OOPIF).leaf_sha256, sha(NEW_LEAF));
      assert.equal(got.documents.find(d => d.frame_id === 'SAME').certificate_state, 'unknown');
      assert.ok(got.documents.every(d => d.remote_address === null), 'a rescan invents no connected address');
      assert.equal((await w.engine.call('page.login_fields', { target_id: OTHER })).fields[0].leaf_sha256, sha(LEAF));
    } finally { await w.close(); }
  });
});
