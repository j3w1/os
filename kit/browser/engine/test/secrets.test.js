'use strict';
// Mocked: a filled value never appears in anything the engine writes: responses, refusals,
// errors, events, diagnostics, or Playwright's own debug logging (switched on here on purpose).

const { describe, test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { startWorld, tmpdir } = require('./support/harness');
const redact = require('../lib/redact');
const { RpcServer } = require('../lib/rpc');
const { loadModules } = require('../lib/modules');

const PAGE = 'PAGE0000000000000000000000000001';
// Quote and backslash: the value must not leak in its JSON-escaped form either.
const SECRET = 'CE-synthetic"secret\\Zq7-0041';

const world = [{
  targetId: PAGE, url: 'http://127.0.0.1:9/login', title: 'login',
  frames: [{ id: PAGE, url: 'http://127.0.0.1:9/login', securityOrigin: 'http://127.0.0.1:9', loaderId: 'L-MAIN' }],
  nodes: [
    { backendNodeId: 11, frameId: PAGE, nodeName: 'INPUT', attributes: ['type', 'password'], state: { type: 'password' } },
    { backendNodeId: 12, frameId: PAGE, nodeName: 'INPUT', attributes: ['type', 'password'], state: { type: 'password', visible: false } },
  ],
}];
const fill = (over = {}) => ({ target_id: PAGE, frame_id: PAGE, backend_node_id: 11, expected_origin: 'http://127.0.0.1:9', loader_id: 'L-MAIN', value: SECRET, ...over });

describe('no secret in output', () => {
  test('a lost fill response keeps a possible inserted code masked beyond the grace period', async () => {
    const w = await startWorld({ pages: world, redactionClock: true });
    const code = '829301';
    try {
      w.fake.hooks['Input.insertText'] = () => { throw Object.assign(new Error('response lost'), { code: -32000 }); };
      assert.equal((await w.engine.rpc('page.fill_secret', fill({ value: code }))).error.data.reason, 'fill_failed');
      await w.engine.advanceRedaction(redact.GRACE_MS + 1500);
      w.fake.targets.get(PAGE).title = 'echo ' + code;
      for (const s of [w.fake.root, ...w.fake.sessions.values()]) {
        if (s.discover) w.fake.emit(s.id, 'Target.targetInfoChanged', { targetInfo: w.fake.info(w.fake.targets.get(PAGE)) });
      }
      const changed = await w.engine.waitEvent('event.target', p => p.change === 'changed' && p.title.startsWith('echo '));
      assert.equal(changed.params.title, 'echo ' + redact.MARK);
      assert.ok(!w.engine.output().includes(code));
    } finally {
      await w.close();
    }
  });

  test('an unavailable target check after a lost insert cannot release masking', async () => {
    const w = await startWorld({ pages: world, redactionClock: true });
    const code = '539182';
    try {
      w.fake.hooks['Input.insertText'] = () => {
        w.fake.hooks['Target.getTargetInfo'] = () => { throw Object.assign(new Error('target check failed'), { code: -32000 }); };
        throw Object.assign(new Error('response lost'), { code: -32000 });
      };
      assert.equal((await w.engine.rpc('page.fill_secret', fill({ value: code }))).error.data.reason, 'fill_failed');
      await w.engine.advanceRedaction(redact.GRACE_MS + 1500);
      w.fake.targets.get(PAGE).title = 'echo ' + code;
      for (const s of [w.fake.root, ...w.fake.sessions.values()]) {
        if (s.discover) w.fake.emit(s.id, 'Target.targetInfoChanged', { targetInfo: w.fake.info(w.fake.targets.get(PAGE)) });
      }
      const changed = await w.engine.waitEvent('event.target', p => p.change === 'changed' && p.title.startsWith('echo '));
      assert.equal(changed.params.title, 'echo ' + redact.MARK);
    } finally {
      await w.close();
    }
  });

  test('success, every refusal, an error that quotes it, and a page that echoes it', async () => {
    const debugFile = path.join(require('node:os').tmpdir(), `ce-engine-debug-${process.pid}.log`);
    const w = await startWorld({ pages: world, env: { DEBUG: 'pw:*,pw:protocol', DEBUG_FILE: debugFile, PWDEBUG: '1' } });
    try {
      assert.deepEqual((await w.engine.call('page.fill_secret', fill())).filled, true);
      for (const p of [fill({ expected_origin: 'http://localhost:9' }), fill({ loader_id: 'L-X' }), fill({ backend_node_id: 12 }), fill({ backend_node_id: 99 }), fill({ target_id: 'GONE' }), fill({ backend_node_id: 'x' })])
        assert.ok((await w.engine.rpc('page.fill_secret', p)).error);
      w.fake.hooks['Input.insertText'] = p => { throw Object.assign(new Error(`could not insert ${p.text}`), { code: -32000 }); };
      assert.equal((await w.engine.rpc('page.fill_secret', fill())).error.data.reason, 'fill_failed');
      delete w.fake.hooks['Input.insertText'];

      // A page that reflects the value into its title right after the fill.
      await w.engine.call('page.fill_secret', fill());
      w.fake.targets.get(PAGE).title = `welcome ${SECRET}`;
      for (const s of [w.fake.root, ...w.fake.sessions.values()]) if (s.discover) w.fake.emit(s.id, 'Target.targetInfoChanged', { targetInfo: w.fake.info(w.fake.targets.get(PAGE)) });
      const changed = await w.engine.waitEvent('event.target', p => p.change === 'changed' && p.title.startsWith('welcome'));
      assert.equal(changed.params.title, 'welcome [REDACTED]');

      // Diagnostics path: an unexpected step failure is logged without its error text.
      assert.match(w.engine.stderr, /page\.fill_secret failed at an unexpected step/);
      // The fake browser did receive it (so the checks below mean something).
      assert.ok(w.fake.log.some(m => m.method === 'Input.insertText' && m.params.text === SECRET));
    } finally {
      await w.close();
    }
    const escaped = JSON.stringify(SECRET).slice(1, -1);
    for (const needle of [SECRET, escaped, 'synthetic"secret', 'Zq7-0041']) {
      assert.ok(!w.engine.stdout.includes(needle), `stdout contains ${needle}`);
      assert.ok(!w.engine.stderr.includes(needle), `stderr contains ${needle}`);
    }
    assert.ok(!w.engine.stderr.includes('Input.insertText'), 'Playwright protocol logging stayed off');
    assert.ok(!fs.existsSync(debugFile) || !fs.readFileSync(debugFile, 'utf8').includes('Zq7-0041'));
    fs.rmSync(debugFile, { force: true });
  });
});

describe('snapshot and RPC escaping depths', () => {
  // One inert non-credential probe. Assertions report only labels, booleans and counts.
  const probe = ['inert', 'wire', 'control'].join('-') + String.fromCharCode(34, 92, 32, 43, 38, 37, 47);
  const jsonContent = text => JSON.stringify(text).slice(1, -1);
  const jsonForms = [probe];
  for (let depth = 1; depth <= 4; depth++) jsonForms.push(jsonContent(jsonForms.at(-1)));
  const uri = encodeURIComponent(probe);
  const form = new URLSearchParams({ p: probe }).toString().slice(2);
  const forms = [...new Set([...jsonForms, uri, uri.replace(/%20/g, '+'), form, form.replace(/\+/g, '%20')]
    .flatMap(value => [value, value.replace(/%[0-9A-F]{2}/g, m => m.toLowerCase())]))];

  function masked(text, label) {
    assert.equal(forms.some(value => text.includes(value)), false, `${label}: no probe representation`);
    assert.equal(text.split(redact.MARK).length - 1, 1, `${label}: one whole-value replacement`);
  }

  test('real RpcServer.write masks the pinned ARIA name and text layers through J4', t => {
    t.mock.timers.enable({ apis: ['setTimeout'] });
    // Run the pure formatter from the exact locked dependency read-only; no browser or DOM.
    const { dir } = loadModules();
    const bundle = fs.readFileSync(path.join(dir, 'playwright-core/lib/coreBundle.js'), 'utf8');
    const parts = [
      ['function yamlEscapeKeyIfNeeded(', 'var init_yaml ='],
      ['function renderAriaSnapshotAsYaml(', 'function convertToBestGuessRegex('],
    ].map(([start, end]) => {
      const a = bundle.indexOf(start), b = bundle.indexOf(end, a);
      assert.ok(a >= 0 && b > a, 'the locked formatter boundaries exist');
      return bundle.slice(a, b);
    });
    const render = vm.runInNewContext(parts.join('\n') + '\nrenderAriaSnapshotAsYaml');
    const release = redact.hold(probe);
    try {
      for (let depth = 0; depth <= 2; depth++) {
        for (const surface of ['plain', 'name', 'text']) {
          const label = `${surface} J${depth}`;
          const text = surface === 'plain' ? jsonForms[depth] : render([surface === 'name'
            ? { role: 'textbox', name: jsonForms[depth], ref: 'e1' }
            : { role: 'text', text: '@ ' + jsonForms[depth] }]);
          const chunks = [];
          const output = { write(chunk) { chunks.push(String(chunk)); return true; } };
          redact.guardStream(output);
          new RpcServer({ output }).write({ jsonrpc: '2.0', id: 17, result: {
            response: { jsonrpc: '2.0', id: 23, result: { content: [{ type: 'text', text }], isError: false } },
            untouched: 'ordinary output',
          } });
          const wire = chunks.join('');
          masked(wire, label);
          const frame = JSON.parse(wire);
          const response = frame.result.response;
          assert.ok(frame.jsonrpc === '2.0' && frame.id === 17 && response.jsonrpc === '2.0'
            && response.id === 23 && response.result.isError === false, `${label}: RPC and MCP shape`);
          assert.equal(frame.result.untouched, 'ordinary output');
          assert.equal(response.result.content.length, 1);
          assert.equal(response.result.content[0].type, 'text');
          masked(response.result.content[0].text, `${label}: decoded content`);
        }
      }
    } finally { release(); t.mock.timers.tick(redact.GRACE_MS); }
  });

  test('shared scrubFile and stdout/stderr guards keep every form and writable semantics', t => {
    t.mock.timers.enable({ apis: ['setTimeout'] });
    const release = redact.hold(probe);
    const dir = tmpdir('wire');
    const file = path.join(dir, 'output.txt');
    try {
      for (const [index, value] of forms.entries()) {
        fs.writeFileSync(file, `before ${value} after`);
        assert.equal(redact.scrubFile(file), true, `file form ${index}`);
        assert.equal(fs.readFileSync(file, 'utf8') === `before ${redact.MARK} after`, true, `file form ${index}: masked`);
        assert.equal(redact.scrubFile(file), false, 'already scrubbed');
        for (const channel of ['stdout', 'stderr']) {
          let written, called = 0;
          const stream = { write(chunk, encoding, cb) {
            assert.equal(this, stream, `${channel}: writable receiver`);
            written = String(chunk);
            if (cb) cb();
            return false;
          } };
          redact.guardStream(stream);
          assert.equal(stream.write(Buffer.from(`before ${value} after`), () => called++), false);
          assert.equal(called, 1, `${channel}: callback`);
          masked(written, `${channel} form ${index}`);
        }
      }
    } finally { release(); t.mock.timers.tick(redact.GRACE_MS); fs.rmSync(dir, { recursive: true, force: true }); }
  });

  test('the added depths retain shared holds, minimum length and the full release grace', t => {
    t.mock.timers.enable({ apis: ['setTimeout'] });
    const release = redact.hold(probe);
    const other = release.share();
    release();
    release();
    t.mock.timers.tick(redact.GRACE_MS + 1);
    masked(redact.scrub(jsonForms[4]), 'another holder remains');
    other();
    t.mock.timers.tick(redact.GRACE_MS - 1);
    masked(redact.scrub(jsonForms[4]), 'full grace remains');
    t.mock.timers.tick(1);
    assert.equal(redact.scrub(jsonForms[4]) === jsonForms[4], true, 'released after the full grace');
    const short = redact.hold('abc');
    assert.equal(redact.scrub('abc'), 'abc');
    short.share()();
    short();
    assert.equal(redact.HOLD_MS, 2 ** 31 - 1);
  });
});

describe('redaction holds', () => {
  test('scrub and scrubFile replace held values, also JSON-escaped; nothing when none is held', () => {
    const dir = tmpdir('redact');
    const file = path.join(dir, 'snapshot.yml');
    fs.writeFileSync(file, `- textbox "Password": ${SECRET}\n`);
    assert.equal(redact.scrubFile(file), false, 'no hold, file untouched');
    const release = redact.hold(SECRET);
    assert.equal(redact.scrub(`a ${SECRET} b ${JSON.stringify(SECRET)}`), `a ${redact.MARK} b "${redact.MARK}"`);
    assert.equal(redact.scrubFile(file), true);
    assert.equal(fs.readFileSync(file, 'utf8'), `- textbox "Password": ${redact.MARK}\n`);
    release();
    assert.equal(redact.count(), 1, 'still held during the grace period');
    assert.equal(redact.scrub('abc'), 'abc');
    fs.rmSync(dir, { recursive: true, force: true });
  });

  test('after a successful fill the value stays redacted past the grace period', { timeout: 60_000 }, async () => {
    const w = await startWorld({ pages: world, redactionClock: true, initExtra: { allowed_tools: ['browser_start_tracing', 'browser_snapshot'], mcp_capabilities: ['devtools'] } });
    try {
      await w.engine.call('page.fill_secret', fill());
      await w.engine.advanceRedaction(redact.GRACE_MS + 1500);
      // Also cross a second grace window while the tab stays open.
      await w.engine.advanceRedaction(redact.GRACE_MS + 1500);
      w.fake.targets.get(PAGE).title = `later ${SECRET}`;
      for (const s of [w.fake.root, ...w.fake.sessions.values()]) if (s.discover) w.fake.emit(s.id, 'Target.targetInfoChanged', { targetInfo: w.fake.info(w.fake.targets.get(PAGE)) });
      const changed = await w.engine.waitEvent('event.target', p => p.change === 'changed' && p.title.startsWith('later'));
      assert.equal(changed.params.title, `later ${redact.MARK}`);
      // No trace or recording may start while the value may still be in a page.
      await w.engine.call('mcp.open', { session: 'a' });
      const r = await w.engine.call('mcp.message', { session: 'a', message: { jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name: 'browser_start_tracing', arguments: {} } } });
      assert.equal(r.response.error.data.refusal, 'secret_in_page');
    } finally { await w.close(); }
    assert.ok(!w.engine.output().includes(SECRET));
    assert.deepEqual(await w.engine.exited, { code: 0, signal: null });
  });

  test('a tab the filled tab opens holds the value too, after the filled tab closed (DELTAB-3)', { timeout: 60_000 }, async () => {
    // A login form with target=_blank posts into a new tab, whose request log keeps the submitted form.
    const OPENED = 'PAGE0000000000000000000000000002';
    const w = await startWorld({ pages: world, redactionClock: true });
    try {
      await w.engine.call('page.fill_secret', fill());
      w.fake.addTarget({ targetId: OPENED, url: 'http://127.0.0.1:9/home', title: 'home', openerId: PAGE });
      const created = await w.engine.waitEvent('event.target', p => p.change === 'created' && p.target_id === OPENED);
      assert.equal(created.params.opener_id, PAGE);
      w.fake.removeTarget(PAGE);
      await w.engine.waitEvent('event.target', p => p.change === 'destroyed' && p.target_id === PAGE);
      await w.engine.advanceRedaction(redact.GRACE_MS + 1500);
      // Also cross a second grace window while the tab stays open.
      await w.engine.advanceRedaction(redact.GRACE_MS + 1500);
      w.fake.targets.get(OPENED).title = `posted ${SECRET}`;
      for (const s of [w.fake.root, ...w.fake.sessions.values()]) if (s.discover) w.fake.emit(s.id, 'Target.targetInfoChanged', { targetInfo: w.fake.info(w.fake.targets.get(OPENED)) });
      const changed = await w.engine.waitEvent('event.target', p => p.change === 'changed' && p.title.startsWith('posted'));
      assert.equal(changed.params.title, `posted ${redact.MARK}`, 'still held while the tab it opened is open');
    } finally { await w.close(); }
    assert.ok(!w.engine.output().includes(SECRET));
    assert.deepEqual(await w.engine.exited, { code: 0, signal: null });
  });

  test('a shared hold ends only when every holder released it', () => {
    const release = redact.hold('Shared-synthetic-Value-77');
    const other = release.share();
    release();
    release();                    // twice changes nothing
    assert.equal(redact.scrub('x Shared-synthetic-Value-77'), `x ${redact.MARK}`);
    other();
    assert.equal(redact.scrub('x Shared-synthetic-Value-77'), `x ${redact.MARK}`, 'and the grace period still holds it');
    const short = redact.hold('abc');
    assert.equal(typeof short.share().share, 'function', 'a value too short to hold shares nothing, and does not fail');
  });

  test('a submitted form keeps the value in the network log: its URL and form encodings are redacted, for the tab\'s lifetime', () => {
    // The probe's passwords (REL-1): a form POST sent them as password=Syn%26thetic+Probe%21x and
    // password=Syn%22the%5Ctic-Probe after the page navigated away.
    const values = ['Syn&thetic Probe!x', 'Syn"the\\tic-Probe', "CE (synthetic) ~ 'secret' * é+1"];
    const releases = values.map(v => redact.hold(v));
    try {
      for (const v of values) {
        const form = new URLSearchParams({ password: v }).toString();       // a submitted form, URLSearchParams
        assert.equal(redact.scrub(`login=probe&${form}`), `login=probe&password=${redact.MARK}`, v);
        assert.equal(redact.scrub(form.replace(/%[0-9A-F]{2}/g, m => m.toLowerCase())), `password=${redact.MARK}`, v);
        assert.equal(redact.scrub(`?q=${encodeURIComponent(v)}&x`), `?q=${redact.MARK}&x`, v);
        // A JSON body in a query string, and that JSON as the engine writes it inside its own JSON output.
        const body = encodeURIComponent(JSON.stringify({ password: v }));
        assert.equal(redact.scrub(body), `${encodeURIComponent('{"password":"')}${redact.MARK}${encodeURIComponent('"}')}`, v);
        assert.ok(!redact.scrub(JSON.stringify({ text: `body: ${form}` })).includes(form.slice(9)), v);
        const nested = JSON.stringify({ text: JSON.stringify({ password: v }) });     // a JSON body inside JSON output
        assert.ok(!redact.scrub(nested).includes(JSON.stringify(JSON.stringify(v).slice(1, -1)).slice(1, -1)), v);
      }
      // engine.js releases a fill's hold when its tab closes, and otherwise only after HOLD_MS: that is the longest
      // delay a timer has (a longer one would fire at once), not 15 minutes.
      assert.equal(redact.HOLD_MS, 2 ** 31 - 1);
    } finally {
      for (const release of releases) release();
    }
  });
});


describe('redaction-only clock fixture', () => {
  test('native delay normalization, callback order, cancellation and share boundaries', () => {
    const { spawnSync } = require('node:child_process');
    const script = `
      const assert = require('node:assert/strict');
      const clock = require(process.argv[1]).install(process.argv[2]);
      const { timers, redact } = clock;
      assert.equal(redact.GRACE_MS, 10000);
      assert.equal(redact.HOLD_MS, 2 ** 31 - 1);
      for (const delay of [0, -1, NaN, Infinity, 2 ** 31, 2 ** 31 - 1, 10.9]) {
        const real = setTimeout(() => {}, delay);
        const token = timers.setTimeout(() => {}, delay);
        assert.equal(clock.advance(0).delays[0], Math.trunc(real._idleTimeout));
        clearTimeout(real);
        timers.clearTimeout(token);
      }
      for (const delay of [1n, Symbol('delay')]) {
        assert.throws(() => setTimeout(() => {}, delay), TypeError);
        assert.throws(() => timers.setTimeout(() => {}, delay), TypeError);
      }
      assert.throws(() => timers.setTimeout(null, 1), TypeError);
      const events = [];
      timers.setTimeout(() => { events.push('one'); timers.setTimeout(() => events.push('nested'), 1); }, 1);
      timers.setTimeout(() => events.push('two'), 2);
      const cancelled = timers.setTimeout(() => events.push('cancelled'), 1);
      timers.clearTimeout(cancelled);
      clock.advance(2);
      assert.deepEqual(events, ['one', 'two', 'nested']);
      const release = redact.hold('Synthetic-reshare-value');
      release(); release();
      assert.equal(clock.advance(9999).held, 1);
      const shared = release.share();
      assert.equal(clock.advance(10001).held, 1, 're-share cancels the original grace timer');
      shared(); shared();
      assert.equal(clock.advance(9999).held, 1);
      assert.equal(clock.advance(1).held, 0);
      assert.equal(typeof redact.hold('abc').share, 'function');
      assert.equal(clock.advance(0).held, 0);
      const engine = new clock.Engine({ notify() {}, diag() {} });
      let detached = false;
      const kept = { timer: null, session: { detach() { detached = true; } } };
      engine.kept.set('K', kept);
      engine._touchKept('K');
      assert.equal(typeof kept.timer.hasRef, 'function', 'non-holder timers are native Timeout objects');
      assert.equal(kept.timer.hasRef(), false, 'production unref stays native');
      clock.advance(1000000);
      assert.equal(detached, false, 'virtual redaction time cannot expire a native kept-session timer');
      assert.equal(engine.kept.has('K'), true);
      clearTimeout(kept.timer);
    `;
    const result = spawnSync(process.execPath, ['-e', script,
      path.join(__dirname, 'support/redaction-clock.js'), path.resolve(__dirname, '..')],
      { encoding: 'utf8', timeout: 10000 });
    assert.equal(result.status, 0, result.stdout + result.stderr);
    assert.equal(result.signal, null);
  });

  test('only redaction deadlines advance; RPC timers and child exit remain native', async () => {
    const w = await startWorld({ pages: world, redactionClock: true });
    const OPENED = 'PAGE0000000000000000000000000002';
    try {
      await w.engine.call('page.fill_secret', fill());
      const initial = await w.engine.advanceRedaction(0);
      assert.deepEqual(initial.delays, [redact.HOLD_MS]);
      assert.deepEqual(initial.unrefed, [true]);
      // Unrelated protocol processing still answers after a large virtual advance.
      await w.engine.advanceRedaction(25000);
      assert.equal((await w.engine.call('engine.status')).state, 'connected');
      w.fake.addTarget({ targetId: OPENED, url: 'http://127.0.0.1:9/home', title: 'home', openerId: PAGE });
      await w.engine.waitEvent('event.target', p => p.change === 'created' && p.target_id === OPENED);
      w.fake.removeTarget(PAGE);
      await w.engine.waitEvent('event.target', p => p.change === 'destroyed' && p.target_id === PAGE);
      assert.equal((await w.engine.advanceRedaction(25000)).held, 1);
      w.fake.removeTarget(OPENED);
      await w.engine.waitEvent('event.target', p => p.change === 'destroyed' && p.target_id === OPENED);
      const grace = await w.engine.advanceRedaction(9999);
      assert.equal(grace.held, 1);
      assert.deepEqual(grace.delays, [redact.GRACE_MS]);
      assert.deepEqual(grace.unrefed, [true]);
      const expired = await w.engine.advanceRedaction(1);
      assert.equal(expired.held, 0);
      assert.deepEqual(expired.delays, []);
      assert.equal((await w.engine.call('engine.status')).state, 'connected');
    } finally { await w.close(); }
    assert.deepEqual(await w.engine.exited, { code: 0, signal: null });
    assert.ok(!w.engine.output().includes(SECRET));
  });
});
