'use strict';
// Re-check B1/B2: real headless Chromium, synthetic TLS fixtures on loopback, a private mount namespace for managed
// policy. Run only from live.test.js via unshare -Urmn: no live profile, broker, vault, LAN or external network.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const https = require('node:https');
const net = require('node:net');
const { spawn, spawnSync } = require('node:child_process');
const { EngineProcess, initParams, tmpdir } = require('../support/harness');
const { modulesDir } = require('../../lib/modules');
const live = require('./support');

function command(name, args) {
  const r = spawnSync(name, args, { encoding: 'utf8', timeout: 15_000 });
  assert.equal(r.status, 0, `${name} failed: ${r.stderr || r.error || ''}`);
}

async function guardDocument(engine, event) {
  const child = spawn('python3', ['-I', path.join(__dirname, 'certificate-guard.py')], { stdio: ['pipe', 'pipe', 'pipe'] });
  const timer = setTimeout(() => child.kill('SIGKILL'), 10_000);
  let buffer = '', errors = '', result, pending = Promise.resolve();
  child.stderr.on('data', d => { errors += d; });
  child.stdout.on('data', d => {
    buffer += d;
    let end;
    while ((end = buffer.indexOf('\n')) >= 0) {
      const message = JSON.parse(buffer.slice(0, end));
      buffer = buffer.slice(end + 1);
      if (message.guard) result = message.guard;
      else pending = pending.then(async () => {
        const answer = await engine.call(message.method, message.params, 5000);
        child.stdin.write(JSON.stringify(answer) + '\n');
      });
    }
  });
  child.stdin.write(JSON.stringify(event) + '\n');
  const code = await new Promise((resolve, reject) => { child.once('error', reject); child.once('exit', resolve); });
  clearTimeout(timer);
  await pending;
  assert.equal(code, 0, errors);
  assert.equal(result?.length, 1, 'the real controller guard records one closure');
  return result[0];
}

async function run() {
  const mode = process.argv[2];
  const dir = tmpdir('certs');
  let launcher, engine, fixture, changed, xvfb, fd, succeeded = false;
  try {
    // unshare creates a disconnected network namespace: enable only its loopback device.
    command('ip', ['link', 'set', 'lo', 'up']);
    for (const name of ['policy', 'profile', 'downloads', 'home', 'tmp', 'out', 'cache']) fs.mkdirSync(path.join(dir, name));
    const windowFile = path.join(dir, 'policy', 'om-cert-window.json');
    const window = hosts => {
      fs.writeFileSync(windowFile + '.tmp', JSON.stringify({ SSLErrorOverrideAllowedForOrigins: hosts }));
      fs.chmodSync(windowFile + '.tmp', 0o644);
      fs.renameSync(windowFile + '.tmp', windowFile);
    };
    fs.writeFileSync(path.join(dir, 'policy', 'om-browser.json'), JSON.stringify({ SSLErrorOverrideAllowed: false }));
    window(['r2', 'b2'].includes(mode) ? ['nas.lan'] : []);
    command('mount', ['--bind', path.join(dir, 'policy'), '/etc/chromium/policies/managed']);
    command('openssl', ['req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1', '-subj', '/CN=nas.lan',
      '-addext', 'subjectAltName=DNS:nas.lan', '-keyout', path.join(dir, 'key.pem'), '-out', path.join(dir, 'cert.pem')]);
    fixture = https.createServer({ key: fs.readFileSync(path.join(dir, 'key.pem')), cert: fs.readFileSync(path.join(dir, 'cert.pem')) },
      (req, res) => { res.writeHead(200, { 'Content-Type': 'text/html' }); res.end('<title>Synthetic device</title>fixture'); });
    await new Promise(resolve => fixture.listen(0, '127.0.0.1', resolve));
    const url = `https://nas.lan:${fixture.address().port}/`;
    live.seedProfile(path.join(dir, 'profile'), path.join(dir, 'downloads'));
    fd = fs.openSync(dir, 'r'); // keep the Unix socket path short even under CE's long task scratch path
    const short = `/proc/${process.pid}/fd/${fd}`;
    if (['r1', 'f1', 'q2'].includes(mode)) xvfb = await live.startXvfb(path.join(dir, 'xvfb.log'));
    launcher = await live.startLauncher({ socket: `/proc/${process.pid}/fd/${fd}/cdp.sock`, profileDir: path.join(dir, 'profile'),
      display: xvfb?.display || ':0', logFile: path.join(dir, 'chromium.log'), modulesDir: modulesDir(),
      env: { HOME: path.join(short, 'home'), TMPDIR: path.join(short, 'tmp') },
      extra: [...(['r1', 'f1', 'q2'].includes(mode) ? [] : ['--headless=new']), '--no-sandbox', '--disable-background-networking', '--no-proxy-server',
        '--host-resolver-rules=MAP nas.lan 127.0.0.1, MAP * ~NOTFOUND'] });
    const connect = async () => {
      engine = new EngineProcess({ env: { HOME: path.join(dir, 'home'), TMPDIR: path.join(dir, 'tmp') } });
      await engine.call('engine.init', initParams(dir, launcher.endpoint), 45_000);
    };
    const cdp = (target, method, params = {}, extra = {}) => engine.call('cdp.send', { target, method, params, ...extra }, 10_000);
    const blank = async () => {
      const mark = engine.mark();
      const target = (await cdp('browser', 'Target.createTarget', { url: 'about:blank' })).result.targetId;
      // A navigation listener and Network.enable must be installed before the race begins.
      await engine.call('page.certificate_documents', { target_id: target });
      await cdp(target, 'Page.navigate', { url: 'data:text/html,<title>Ready</title>' });
      await engine.waitEventAfter(mark, 'event.navigation', p => p.target_id === target, 5000);
      return target;
    };
    const warning = async target => {
      const mark = engine.mark();
      await cdp(target, 'Page.navigate', { url });
      await engine.waitEventAfter(mark, 'event.navigation', p => p.target_id === target && p.url.startsWith('chrome-error://'), 5000);
      return engine.call('page.certificate', { target_id: target });
    };
    // A Chromium kept busy from its first moment can hold the old policy for more than half a minute (#1341). Leave it
    // quiet first, then open the window and go on only when Chromium itself shows the warning as passable.
    const openWindow = async target => {
      await live.sleep(6000);
      window(['nas.lan']);
      await live.sleep(6000);
      for (const end = Date.now() + 15_000; Date.now() < end; await live.sleep(1500)) {
        const now = await warning(target);
        if (now.overridable) return now;
      }
      throw new Error('Chromium never took up the open window');
    };

    if (['r1', 'r2', 'r3', 'f1', 'q2'].includes(mode)) {
      if (mode === 'f1') {
        await connect();
        const shown = await blank();
        await openWindow(shown);
        // A warning left open would start the controller's own automatic flow and hold input by itself.
        const mark = engine.mark();
        await cdp(shown, 'Page.navigate', { url: 'about:blank' });
        await engine.waitEventAfter(mark, 'event.navigation', p => p.target_id === shown && p.url === 'about:blank', 5000);
        await engine.rpc('engine.shutdown', {}, 10_000);
        engine.kill();
        engine = undefined;
      }
      command('openssl', ['req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1', '-subj', '/CN=nas.lan',
        '-addext', 'subjectAltName=DNS:nas.lan', '-keyout', path.join(dir, 'changed-key.pem'), '-out', path.join(dir, 'changed-cert.pem')]);
      let changedRequests = 0;
      changed = https.createServer({ key: fs.readFileSync(path.join(dir, 'changed-key.pem')),
        cert: fs.readFileSync(path.join(dir, 'changed-cert.pem')) }, (req, res) => {
        changedRequests++; res.end('<title>Unaccepted changed device</title>');
      });
      await new Promise(resolve => changed.listen(0, '127.0.0.1', resolve));
      const unused = net.createServer();
      await new Promise(resolve => unused.listen(0, '127.0.0.1', resolve));
      const port = unused.address().port;
      await new Promise(resolve => unused.close(resolve));
      const child = spawn('python3', ['-I', path.join(__dirname, 'certificate-controller.py')], {
        stdio: ['pipe', 'pipe', 'pipe'], env: { ...process.env, PYTHONDONTWRITEBYTECODE: '1' } });
      let output = '';
      child.stdout.on('data', d => { output += d; });
      child.stderr.on('data', d => { output += d; });
      child.stdin.end(JSON.stringify({ dir, mode, endpoint: launcher.endpoint, modules: modulesDir(),
        display: xvfb?.display || ':0', url, changed_url: `https://nas.lan:${changed.address().port}/`,
        dns_url: 'https://gone.example.test/', refused_url: `https://nas.lan:${port}/` }) + '\n');
      const code = await new Promise((resolve, reject) => { child.once('error', reject); child.once('exit', resolve); });
      fs.writeFileSync(path.join(dir, 'controller-result.log'), output);
      process.stdout.write(output + `changed_certificate_requests=${changedRequests}\n`);
      assert.equal(code, 0, output);
      assert.equal(changedRequests, 0, 'unaccepted leaf B must receive no request');
      const summaries = {
        r1: 'R1: in-flight desktop typing stopped before automatic policy open; changed leaf not loaded',
        r2: 'R2: controller restarts during open window and after close retained the policy hold',
        r3: 'R3: DNS and refused HTTPS errors released both holds; real certificate warning stayed held',
        q2: 'Q2: new controller fenced queued old open; zero input during margin and changed-leaf requests',
        f1: 'F1: queued open fenced after close; zero input during margin and changed-leaf requests',
      };
      process.stdout.write(summaries[mode] + '\n');
      succeeded = true;
      return;
    }
    await connect();
    const target = await blank();
    const before = mode === 'b1' ? await openWindow(target) : await warning(target);
    assert.equal(before.interstitial, true);
    assert.equal(before.overridable, true, 'the synthetic one-host policy window is open');
    if (mode === 'b1') {
      await cdp(target, 'Page.navigate', { url: 'about:blank' });
      const next = await blank();
      window([]);                         // the broker's atomic close, without touching the host's policy
      const closedAt = Date.now();
      const mark = engine.mark();
      await cdp(next, 'Page.navigate', { url });
      await engine.waitEventAfter(mark, 'event.navigation', p => p.target_id === next && p.url.startsWith('chrome-error://'), 5000);
      const attempt = await engine.rpc('cdp.send', { target: next, agent: true, method: 'Runtime.evaluate',
        params: { expression: 'certificateErrorPageController.proceed()', returnByValue: true } }, 5000);
      assert.equal(attempt.error?.data?.refusal, 'certificate_interstitial', 'agent Proceed during policy reload lag is refused');
      let after = await engine.call('page.certificate', { target_id: next });
      // A warning that has just appeared reads as not passable until its own script has run: read again, inside the bound.
      while (!after.overridable && Date.now() - closedAt < 4500) {
        await live.sleep(100);
        after = await engine.call('page.certificate', { target_id: next });
      }
      assert.equal(after.interstitial, true, 'the changed/unrecorded certificate never proceeded');
      assert.equal(after.overridable, true, 'Chromium still honours the closed window during this attempt');
      assert.ok(Date.now() - closedAt < 5000, 'bounded attempt inside the measured reload lag');
      process.stdout.write('B1: closed-window lag confirmed; agent Proceed refused\n');
    } else if (mode === 'b2') {
      // The owner/controller has proceeded once; Chromium remembers that host/leaf decision. The ledger in the
      // guard fixture has no acceptance for it, exactly as after revoke or a decision made outside CE.
      await engine.call('page.cert_proceed', { target_id: target, host: 'nas.lan', sha256: before.leaf_sha256 });
      const end = Date.now() + 5000;
      while (Date.now() < end) {
        const info = (await cdp('browser', 'Target.getTargetInfo', { targetId: target })).result.targetInfo;
        if (info.title === 'Synthetic device') break;
        await live.sleep(25);
      }
      assert.equal((await cdp('browser', 'Target.getTargetInfo', { targetId: target })).result.targetInfo.title, 'Synthetic device');
      await cdp('browser', 'Target.closeTarget', { targetId: target });
      for (let i = 0; i < 3; i++) {
        const mark = engine.mark();
        const fresh = (await cdp('browser', 'Target.createTarget', { url })).result.targetId;
        const event = await engine.waitEventAfter(mark, 'event.certificate',
          p => p.target_id === fresh && p.state === 'loaded', 5000).catch(async () => {
          const info = (await cdp('browser', 'Target.getTargetInfo', { targetId: fresh })).result.targetInfo;
          assert.equal(info.title, 'Synthetic device', 'the direct-target certificate-error document really loaded');
          throw new Error('The direct-target document loaded, but its guard event never arrived');
        });
        assert.equal(event.params.host, 'nas.lan');
        const closed = await guardDocument(engine, event.params);
        assert.equal(closed.closed, true);
        assert.ok(['address_unknown', 'address_public', 'not_in_ledger'].includes(closed.why));
        const targets = (await cdp('browser', 'Target.getTargets')).result.targetInfos;
        assert.ok(!targets.some(t => t.targetId === fresh), 'the guard closes the unaccepted document in the new tab');
      }
      process.stdout.write('B2: remembered unrecorded decision; three direct-target tabs closed by controller guard\n');
    } else throw new Error('unknown certificate regression');
    succeeded = true;
  } finally {
    if (engine) {
      if (!succeeded) fs.writeFileSync(path.join(dir, 'engine.log'), engine.output());
      await engine.rpc('engine.shutdown', {}, 10_000).catch(() => {});
      engine.kill();
    }
    if (launcher) {
      launcher.proc.kill('SIGTERM');
      await new Promise(resolve => { launcher.proc.once('exit', resolve); setTimeout(resolve, 3000).unref(); });
    }
    if (fixture) { fixture.closeAllConnections(); await new Promise(resolve => fixture.close(resolve)); }
    if (changed) { changed.closeAllConnections(); await new Promise(resolve => changed.close(resolve)); }
    if (xvfb) {
      xvfb.proc.kill('SIGTERM');
      await new Promise(resolve => { xvfb.proc.once('exit', resolve); setTimeout(resolve, 3000).unref(); });
    }
    if (fd !== undefined) fs.closeSync(fd);
    // Keep failed-run state for diagnosis; successful runs remove only their own scratch fixture.
    if (succeeded) fs.rmSync(dir, { recursive: true, force: true });
    else process.stderr.write(`Certificate regression state retained: ${dir}\n`);
  }
}
run().catch(e => { process.stderr.write(`${e.stack}\n`); process.exitCode = 1; });
