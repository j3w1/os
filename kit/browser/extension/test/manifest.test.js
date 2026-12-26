'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');

const ROOT = path.join(__dirname, '..');
const manifest = JSON.parse(fs.readFileSync(path.join(ROOT, 'manifest.json'), 'utf8'));
const EXTENSION_ID = 'mknacpmbegbabgjfeficomijcpacbidb';

function idFromKey(key) {
  const hex = crypto.createHash('sha256').update(Buffer.from(key, 'base64')).digest('hex').slice(0, 32);
  return [...hex].map((c) => String.fromCharCode(97 + parseInt(c, 16))).join('');
}

function sources() {
  const out = [];
  const walk = (dir) => {
    for (const name of fs.readdirSync(dir)) {
      const full = path.join(dir, name);
      if (name === 'test') continue;
      if (fs.statSync(full).isDirectory()) walk(full);
      else out.push(full);
    }
  };
  walk(ROOT);
  return out;
}

test('the manifest key is a public key whose id is the fixed extension id', () => {
  const der = Buffer.from(manifest.key, 'base64');
  const key = crypto.createPublicKey({ key: der, format: 'der', type: 'spki' });
  assert.equal(key.asymmetricKeyType, 'rsa');
  assert.equal(idFromKey(manifest.key), EXTENSION_ID);
});

test('Manifest V3 with only the permissions it needs', () => {
  assert.equal(manifest.manifest_version, 3);
  assert.deepEqual(manifest.permissions.sort(), ['nativeMessaging', 'storage', 'webNavigation']);
  assert.equal(manifest.host_permissions, undefined);
  assert.equal(manifest.externally_connectable, undefined, 'no page can message the extension');
  assert.equal(manifest.web_accessible_resources, undefined, 'no page can load its files');
  assert.equal(manifest.background.service_worker, 'background.js');
  const [cs] = manifest.content_scripts;
  assert.deepEqual(cs.matches, ['http://*/*', 'https://*/*']);
  assert.equal(cs.all_frames, true);
  assert.deepEqual(cs.js, ['lib/common.js', 'lib/fields.js', 'content.js']);
  assert.match(manifest.version, /^\d+\.\d+\.\d+$/);
});

test('every file the manifest loads exists, outside the test folder', () => {
  const worker = fs.readFileSync(path.join(ROOT, 'background.js'), 'utf8');
  const imported = [...worker.matchAll(/importScripts\(([^)]*)\)/g)].flatMap((m) => [...m[1].matchAll(/'([^']+)'/g)].map((x) => x[1]));
  for (const rel of [manifest.background.service_worker, ...manifest.content_scripts[0].js, ...imported]) {
    assert.ok(fs.existsSync(path.join(ROOT, rel)), rel);
    assert.ok(!rel.startsWith('test/'), rel);
  }
});

test('the extension has no page: OM Browser\'s policy blocks its chrome-extension:// pages (FINALB-3)', () => {
  // A page of the extension would be where code run through DevTools collects every submitted password; the toolbar
  // popup is such a page, and the policy blocks it too. The note that a login waits in the viewer is in the page.
  assert.equal(manifest.action.default_popup, undefined);
  assert.equal(manifest.options_page, undefined);
  assert.equal(manifest.options_ui, undefined);
  assert.equal(manifest.devtools_page, undefined);
  assert.equal(manifest.side_panel, undefined);
  assert.equal(manifest.chrome_url_overrides, undefined);
  assert.deepEqual(sources().filter((f) => f.endsWith('.html')), []);
  const worker = fs.readFileSync(path.join(ROOT, 'background.js'), 'utf8');
  assert.doesNotMatch(worker, /getURL\(|EXTENSION_ORIGIN|sender\.origin === /, 'no message is taken as from a page of its own');
  // Without a popup, the icon's title says what its badge counts, and nothing when the badge is empty.
  assert.equal(manifest.action.default_title, 'OS Password Manager');
  assert.match(worker, /chrome\.action\.setTitle\(/);
});

test('the code never writes to the console, persistent storage or the page with markup', () => {
  for (const file of sources().filter((f) => f.endsWith('.js'))) {
    const text = fs.readFileSync(file, 'utf8');
    const rel = path.relative(ROOT, file);
    assert.doesNotMatch(text, /\bconsole\.[A-Za-z]/, rel);
    assert.doesNotMatch(text, /storage\.(local|sync)\b/, rel);
    assert.doesNotMatch(text, /\blocalStorage\b|\bsessionStorage\b|indexedDB/, rel);
    assert.doesNotMatch(text, /\.innerHTML\b|\.outerHTML\s*=|insertAdjacentHTML|document\.write/, rel);
    assert.doesNotMatch(text, /\beval\(|new Function\(/, rel);
  }
});

test('the prompt lives in a closed shadow root', () => {
  const text = fs.readFileSync(path.join(ROOT, 'content.js'), 'utf8');
  assert.match(text, /attachShadow\(\{ mode: 'closed' \}\)/);
  assert.doesNotMatch(text, /mode: 'open'/);
});

test('the native-messaging manifest template allows this extension only', () => {
  const tpl = JSON.parse(fs.readFileSync(path.join(ROOT, '../../templates/chromium-native-messaging-host.json'), 'utf8'));
  assert.deepEqual(tpl, {
    name: 'com.example.ce_browser',
    description: tpl.description,
    path: '/usr/local/lib/ce-dev/bin/ce-browser-native',
    type: 'stdio',
    allowed_origins: ['chrome-extension://' + EXTENSION_ID + '/'],
  });
});
